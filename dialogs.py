"""Dialogs for adding downloads, configuring Wayline, and finding page links."""

from dataclasses import replace
from html import escape
import ntpath
import os
from pathlib import Path
import platform
from queue import Empty, SimpleQueue
import shutil
from threading import Event, Thread
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from PySide6.QtCore import QDateTime, QTime, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox,
    QHeaderView,
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea, QSlider, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from categories import BUILTIN_CATEGORIES, CategoryRule
from file_icons import FileIconWidget
from manager import category_for, filename_for, format_bytes, sanitize_source_page, validate_url
from proxy_routing import validate_proxy_url
from sources import discover, extract_links_from_text
from theme import CALIBRE_EDITIONS, SPACE, colors, styles
from transfer import DownloadOptions, connection_host, probe_url_metadata


def _label(text, style='', *, wrap=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    if style:
        label.setObjectName(style)
    return label


def _heading(layout, title, description=''):
    layout.addWidget(_label(title, 'dialogTitle'))
    if description:
        layout.addWidget(_label(description, 'dialogNote', wrap=True))


def _section(form, title, description=''):
    section = QWidget()
    layout = QVBoxLayout(section)
    layout.setContentsMargins(0, 12, 0, 4)
    layout.setSpacing(4)
    layout.addWidget(_label(title, 'dialogSectionTitle'))
    if description:
        layout.addWidget(_label(description, 'hint', wrap=True))
    form.addRow(section)


def _speed_control(value):
    control = QSpinBox()
    control.setRange(0, 2_147_483_647)
    control.setValue(value)
    control.setSuffix(' KB/s')
    control.setSpecialValueText('Unlimited')
    control.setAccessibleDescription('Kilobytes per second. Zero means unlimited.')
    return control


def _form():
    form = QFormLayout()
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    form.setHorizontalSpacing(16)
    form.setVerticalSpacing(8)
    return form


def _field(form, text, control, layout=None):
    label = QLabel(text)
    label.setBuddy(control)
    control.setAccessibleName(text.replace('&', ''))
    form.addRow(label, control if layout is None else layout)


def _buttons(dialog, layout, action):
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    primary = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
    primary.setObjectName('primary')
    primary.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return primary


def _folder_picker(parent, current):
    field = QLineEdit(current)
    browse = QPushButton('Browse…')
    browse.setAccessibleName('Browse for a download folder')
    browse.setAutoDefault(False)

    def pick():
        folder = QFileDialog.getExistingDirectory(parent, 'Choose download folder', field.text())
        if folder:
            field.setText(str(Path(folder)))

    browse.clicked.connect(pick)
    row = QHBoxLayout()
    row.addWidget(field, 1)
    row.addWidget(browse)
    return field, row


def _is_local_drive_path(value: str) -> bool:
    if not isinstance(value, str) or not value or len(value) > 8_192:
        return False
    if value.startswith('\\\\') or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    if os.name == 'nt':
        expanded = str(Path(value).expanduser())
        drive, _ = ntpath.splitdrive(expanded)
        return ntpath.isabs(expanded) and len(drive) == 2 and drive[0].isalpha() and drive[1] == ':'
    return Path(value).expanduser().is_absolute()


def _folder_value(field):
    value = field.text().strip()
    if not value:
        raise ValueError('Choose a download folder.')
    if value.startswith('\\\\') or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('Choose a local download folder without network UNC paths or control characters.')
    try:
        path = Path(value).expanduser()
        if path.is_symlink() or path.is_junction():
            raise ValueError('Choose a regular local folder, not a symbolic link or junction.')
        for component in (path, *path.parents):
            if component.exists():
                if not component.is_dir():
                    raise ValueError('Choose a folder path that does not point to a file.')
                break
    except (OSError, RuntimeError) as error:
        raise ValueError('Choose a valid download folder.') from error
    return value


def _free_space_info(folder_text: str, required_bytes: int | None = None) -> tuple[str, bool]:
    value = (folder_text or '').strip()
    if not value or value.startswith('\\\\') or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return '', True
    try:
        probe = Path(value).expanduser()
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if not probe.exists() or not probe.is_dir():
            return '', True
        free = shutil.disk_usage(probe).free
    except OSError:
        return '', True
    if type(required_bytes) is int and required_bytes > 0 and free < required_bytes:
        return f'Low disk space: {format_bytes(free)} free (needs {format_bytes(required_bytes)})', False
    return f'Free space on drive: {format_bytes(free)}', True


def expand_url_range(pattern, first, last, width):
    pattern = pattern.strip()
    if pattern.count('*') != 1:
        raise ValueError('Use exactly one * where the number changes.')
    if last < first or last - first >= 500:
        raise ValueError('Choose an ending number that creates between 1 and 500 links.')
    return [validate_url(pattern.replace('*', str(index).zfill(width)))
            for index in range(first, last + 1)]


class BatchDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.links = []
        self.setWindowTitle('Add URL range')
        self.resize(555, 280)
        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])
        _heading(body, 'Add URL range', 'Use * for the number in a series of direct file links.')
        form = _form()
        self.pattern = QLineEdit()
        self.pattern.setPlaceholderText('https://example.com/photos/image-*.jpg')
        _field(form, 'URL &pattern', self.pattern)
        self.first = QSpinBox()
        self.last = QSpinBox()
        for control, value in ((self.first, 1), (self.last, 10)):
            control.setRange(0, 9999999)
            control.setValue(value)
        _field(form, '&First number', self.first)
        _field(form, '&Last number', self.last)
        self.width = QSpinBox()
        self.width.setRange(1, 8)
        self.width.setSpecialValueText('No padding')
        _field(form, 'Minimum &digits', self.width)
        body.addLayout(form)
        self.error = _label('', 'banner', wrap=True)
        self.error.hide()
        body.addWidget(self.error)
        _buttons(self, body, 'Review links')

    def accept(self):
        try:
            self.links = expand_url_range(self.pattern.text(), self.first.value(), self.last.value(), self.width.value())
        except ValueError as error:
            self.error.setText(str(error))
            self.error.show()
            return
        super().accept()


class AddDialog(QDialog):
    def __init__(self, settings, links=None, parent=None):
        super().__init__(parent)
        self.payload = {}
        self.setWindowTitle('Add download')
        self.resize(600, 410)

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])

        def _tones():
            if parent is not None and hasattr(parent, 'surface'):
                return parent.surface.tones
            return colors(settings.appearance_mode, settings.glass_frost, getattr(settings, 'calibre_edition', 'ObsidianVermilion'))

        title_row = QHBoxLayout()
        title_row.setSpacing(12)
        self.preview_icon = FileIconWidget(_tones, size=38)
        title_row.addWidget(self.preview_icon, 0, Qt.AlignmentFlag.AlignTop)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title = _label('Add download', 'dialogTitle')
        title_col.addWidget(self.title)
        title_col.addWidget(_label('Choose a file link and where to save it.', 'dialogNote', wrap=True))
        title_row.addLayout(title_col, 1)
        body.addLayout(title_row)

        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText('Paste a download URL or a magnet link')
        self.urls.setAccessibleName('Download links')
        self.urls.setAccessibleDescription('One link per line')
        self.urls.setTabChangesFocus(True)
        self.urls.setMinimumHeight(68)
        self.urls.setMaximumHeight(112)
        if links:
            self.urls.setPlainText('\n'.join(links))
        links_label = _label('Download &link', 'dialogSectionTitle')
        links_label.setBuddy(self.urls)
        body.addWidget(links_label)
        body.addWidget(self.urls)
        self.zip_preview = QPushButton('Preview ZIP contents')
        self.zip_preview.setAutoDefault(False)
        self.video_quality_btn = QPushButton('Choose video quality…')
        self.video_quality_btn.setAutoDefault(False)
        self.check_info_btn = QPushButton('Check file info')
        self.check_info_btn.setAutoDefault(False)
        self.extract_links = QPushButton('Extract URLs from pasted text')
        self.extract_links.setAutoDefault(False)
        self._probe_stop = Event()
        self._probe_queue: SimpleQueue = SimpleQueue()
        self._probe_timer = QTimer(self)
        self._probe_timer.setInterval(90)
        self._probe_timer.timeout.connect(self._poll_probe)

        def do_extract():
            found = extract_links_from_text(self.urls.toPlainText())
            if found:
                self.urls.setPlainText('\n'.join(found))
                self.status.hide()
            else:
                self._error('No direct HTTP, HTTPS, or FTP URLs were found in the pasted text.', self.urls)

        self.extract_links.clicked.connect(do_extract)

        def update_archive_button():
            raw = self.urls.toPlainText().strip()
            first_line = raw.splitlines()[0].strip() if raw else ''
            try:
                preview_name = Path(urlsplit(first_line).path).name if first_line else 'file'
            except ValueError:
                preview_name = 'file'
            self.preview_icon.set_file(preview_name or 'file', first_line)
            try:
                parsed = urlsplit(raw) if '\n' not in raw else None
                http_single = parsed is not None and parsed.scheme.lower() in {'http', 'https'} and bool(parsed.hostname)
                enabled = http_single and parsed.path.lower().endswith('.zip')
                hls_enabled = http_single and parsed.path.lower().endswith('.m3u8')
            except ValueError:
                http_single = enabled = hls_enabled = False
            self.zip_preview.setVisible(enabled)
            self.video_quality_btn.setVisible(hls_enabled)
            self.check_info_btn.setVisible(http_single and not hls_enabled)
            has_prose = bool(raw) and (' ' in raw or '\t' in raw)
            self.extract_links.setVisible(has_prose)
        def preview_archive():
            from archive_dialog import ArchiveDialog
            try:
                url = validate_url(self.urls.toPlainText().strip())
            except ValueError as error:
                self.status.setText(str(error))
                self.status.show()
                return
            options = DownloadOptions(proxy=settings.proxy, proxy_bypass=getattr(settings, 'proxy_bypass', ''),
                                      username=self.username.text() if self.authenticate.isChecked() else '',
                                      password=self.password.text() if self.authenticate.isChecked() else '')
            ArchiveDialog(url, options, self).exec()
        def choose_video_quality():
            try:
                url = validate_url(self.urls.toPlainText().strip())
            except ValueError as error:
                self.status.setText(str(error))
                self.status.show()
                return
            options = DownloadOptions(proxy=settings.proxy, proxy_bypass=getattr(settings, 'proxy_bypass', ''),
                                      username=self.username.text() if self.authenticate.isChecked() else '',
                                      password=self.password.text() if self.authenticate.isChecked() else '')
            dlg = HlsQualityDialog(url, options, self)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.selected_url:
                self.urls.setPlainText(dlg.selected_url)
                self.status.hide()
        def check_file_info():
            try:
                url = validate_url(self.urls.toPlainText().strip())
            except ValueError as error:
                self.status.setText(str(error))
                self.status.show()
                return
            self._probe_stop.set()
            self._probe_stop = Event()
            self._probe_queue = SimpleQueue()
            self.check_info_btn.setEnabled(False)
            self.probe_info_label.setText('Checking remote file size and resume support…')
            self.probe_info_label.show()
            opts = DownloadOptions(proxy=settings.proxy, proxy_bypass=getattr(settings, 'proxy_bypass', ''),
                                   username=self.username.text() if self.authenticate.isChecked() else '',
                                   password=self.password.text() if self.authenticate.isChecked() else '')
            stop = self._probe_stop
            out = self._probe_queue
            def worker():
                try:
                    out.put((probe_url_metadata(url, opts, stop), ''))
                except Exception as exc:
                    out.put((None, str(exc)))
            Thread(target=worker, name='veloget-add-probe', daemon=True).start()
            self._probe_timer.start()

        self.urls.textChanged.connect(update_archive_button)
        self.zip_preview.clicked.connect(preview_archive)
        self.video_quality_btn.clicked.connect(choose_video_quality)
        self.check_info_btn.clicked.connect(check_file_info)
        helper_row = QHBoxLayout()
        helper_row.setContentsMargins(0, 0, 0, 0)
        helper_row.addWidget(self.check_info_btn)
        helper_row.addWidget(self.zip_preview)
        helper_row.addWidget(self.video_quality_btn)
        helper_row.addWidget(self.extract_links)
        helper_row.addStretch(1)
        body.addLayout(helper_row)
        self.probe_info_label = _label('', 'hint', wrap=True)
        self.probe_info_label.hide()
        body.addWidget(self.probe_info_label)
        update_archive_button()
        body.addWidget(_label('HTTP, HTTPS or FTP. For a batch, paste one link per line.', 'hint', wrap=True))

        form = _form()
        self.folder, picker = _folder_picker(self, settings.folder)
        _field(form, 'Save &to', self.folder, picker)
        self.disk_space_label = _label('', 'hint')
        form.addRow('', self.disk_space_label)
        self.folder.textChanged.connect(lambda _t: self._update_disk_space())
        self._update_disk_space()
        self.use_category_folder = QCheckBox('Use the matching category’s destination when available', self)
        if any(rule.folder for rule in settings.category_rules):
            form.addRow(self.use_category_folder)
            self.use_category_folder.toggled.connect(lambda enabled: self.folder.setEnabled(not enabled))
            self.use_category_folder.toggled.connect(lambda enabled: picker.itemAt(1).widget().setEnabled(not enabled))
            self.use_category_folder.setChecked(True)
        else:
            self.use_category_folder.hide()

        self.name = QLineEdit()
        self.name.setPlaceholderText('Use the filename from the link')
        _field(form, 'File &name', self.name)
        self.urls.textChanged.connect(self._update_filename)
        self._update_filename()

        body.addLayout(form)

        self.more_options = QPushButton('More options')
        self.more_options.setObjectName('sectionLink')
        self.more_options.setCheckable(True)
        self.more_options.setAutoDefault(False)
        self.more_options.setAccessibleDescription('Show category, queue, scheduling and authentication options')
        body.addWidget(self.more_options, 0, Qt.AlignmentFlag.AlignLeft)
        self.options = QWidget()
        options_layout = QVBoxLayout(self.options)
        options_layout.setContentsMargins(0, 0, 0, 0)
        options_layout.setSpacing(12)
        options_form = _form()
        options_layout.addLayout(options_form)
        self.options.hide()
        body.addWidget(self.options)
        self.more_options.toggled.connect(self._show_options)

        self.category = QComboBox()
        self.category.addItem('Automatic', '')
        for category in dict.fromkeys((*BUILTIN_CATEGORIES, *(rule.name for rule in settings.category_rules))):
            self.category.addItem(category, category)
        _field(options_form, '&Category', self.category)

        def apply_category_memory():
            chosen = self.category.currentData()
            remembered = getattr(settings, 'category_folders', {}).get(chosen, '')
            if remembered and not self.use_category_folder.isChecked():
                self.folder.setText(remembered)

        self.category.currentIndexChanged.connect(apply_category_memory)

        self.queue = QLineEdit('Main')
        self.queue.setPlaceholderText('Main')
        _field(options_form, '&Queue', self.queue)

        self.start = QComboBox()
        self.start.addItems(['As soon as possible', 'Start manually', 'At a scheduled time'])
        _field(options_form, '&Start', self.start)
        self.start.currentIndexChanged.connect(self._update_action)

        future = QDateTime.currentDateTime().addSecs(3600)
        future.setTime(QTime(future.time().hour(), future.time().minute()))
        self.scheduled = QDateTimeEdit(future)
        self.scheduled.setDisplayFormat('yyyy-MM-dd HH:mm')
        self.scheduled.setCalendarPopup(True)
        self.scheduled.setAccessibleDescription('Local date and time, using a 24-hour clock')
        _field(options_form, 'Local date and ti&me', self.scheduled)
        options_form.setRowVisible(self.scheduled, False)
        self.start.currentIndexChanged.connect(lambda index: options_form.setRowVisible(self.scheduled, index == 2))

        self.authenticate = QCheckBox('Use a &username and password')
        options_form.addRow(self.authenticate)
        self.username = QLineEdit()
        _field(options_form, '&Username', self.username)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        _field(options_form, '&Password', self.password)
        self.remember_login = QCheckBox('Save this site login in Windows Credential Manager')
        options_form.addRow(self.remember_login)
        auth_help = _label('Saved logins apply only to this protocol, hostname and port. Plain FTP sends sign-in details without encryption.', 'hint', wrap=True)
        options_form.addRow(auth_help)

        def show_authentication(visible):
            for widget in (self.username, self.password, self.remember_login, auth_help):
                options_form.setRowVisible(widget, visible)

        self.authenticate.toggled.connect(show_authentication)
        show_authentication(False)
        self.status = _label('', 'banner', wrap=True)
        self.status.hide()
        body.addWidget(self.status)
        body.addSpacing(4)
        self.add_button = _buttons(self, body, 'Start download')
        self._update_action()
        self.urls.setFocus()
        self._probed_bytes: int | None = None

    def _update_disk_space(self):
        text, ok = _free_space_info(self.folder.text(), getattr(self, '_probed_bytes', None))
        self.disk_space_label.setText(text)
        self.disk_space_label.setObjectName('hint' if ok else 'chronoAccent')
        self.disk_space_label.style().unpolish(self.disk_space_label)
        self.disk_space_label.style().polish(self.disk_space_label)
        self.disk_space_label.setVisible(bool(text))

    def _poll_probe(self):
        try:
            meta, err = self._probe_queue.get_nowait()
        except Empty:
            return
        self._probe_timer.stop()
        self.check_info_btn.setEnabled(True)
        if err or not meta:
            self.probe_info_label.setText(f'Could not probe file: {err}' if err else 'No file metadata available.')
            return
        self._probed_bytes = meta.get('total')
        size_txt = format_bytes(self._probed_bytes) if self._probed_bytes is not None else 'Unknown size'
        res_txt = 'Byte-range resumable' if meta.get('resumable') else 'Single stream'
        parts = [size_txt, res_txt]
        if meta.get('content_type'):
            parts.append(meta['content_type'])
        self.probe_info_label.setText(' · '.join(parts))
        if meta.get('filename') and not self.name.text().strip() and self.name.isEnabled():
            self.name.setText(filename_for(self.urls.toPlainText().strip(), meta['filename']))
            self.preview_icon.set_file(self.name.text(), self.urls.toPlainText().strip())
        self._update_disk_space()

    def done(self, result):
        self._probe_stop.set()
        if self._probe_timer.isActive():
            self._probe_timer.stop()
        super().done(result)

    def _show_options(self, visible):
        self.options.setVisible(visible)
        self.more_options.setText('Fewer options' if visible else 'More options')
        self.layout().activate()
        self.resize(self.width(), self.sizeHint().height())

    def _update_action(self):
        count = sum(bool(line.strip()) for line in self.urls.toPlainText().split('\n'))
        title = 'Add downloads' if count > 1 else 'Add download'
        self.title.setText(title)
        self.setWindowTitle(title)
        if hasattr(self, 'add_button'):
            mode = self.start.currentIndex()
            self.add_button.setText('Schedule downloads' if mode == 2 else 'Add to queue' if mode == 1
                                    else 'Start downloads' if count > 1 else 'Start download')

    def _update_filename(self):
        count = sum(bool(line.strip()) for line in self.urls.toPlainText().split('\n'))
        self.name.setEnabled(count <= 1)
        self.name.setPlaceholderText('Use filenames from the links' if count > 1 else 'Use the filename from the link')
        self._update_action()

    def _error(self, message, control):
        self.status.setText(message)
        self.status.show()
        if self.options.isAncestorOf(control):
            self.more_options.setChecked(True)
        control.setFocus()

    def accept(self):
        source = self.urls.toPlainText().strip()
        if source.lower().startswith('magnet:'):
            from torrent_links import validate_magnet
            try:
                self.payload = {'magnet': validate_magnet(source)}
            except ValueError as error:
                self._error(str(error), self.urls)
                return
            super().accept()
            return
        urls = []
        for number, line in enumerate(self.urls.toPlainText().split('\n'), 1):
            if line.strip():
                try:
                    urls.append(validate_url(line))
                except ValueError as error:
                    self._error(f'Line {number}. {error}', self.urls)
                    cursor = self.urls.textCursor()
                    cursor.setPosition(self.urls.document().findBlockByNumber(number - 1).position())
                    self.urls.setTextCursor(cursor)
                    return
        if not urls:
            self._error('Enter at least one download link.', self.urls)
            return
        try:
            folder = '' if self.use_category_folder.isChecked() else _folder_value(self.folder)
        except ValueError as error:
            self._error(str(error), self.folder)
            return

        mode = self.start.currentIndex()
        due = self.scheduled.dateTime().toMSecsSinceEpoch() / 1000 if mode == 2 else None
        if due is not None and due <= time():
            self._error('Choose a time in the future.', self.scheduled)
            return

        username = password = ''
        if self.authenticate.isChecked():
            username, password = self.username.text().strip(), self.password.text()
            if not username:
                self._error('Enter a username for authentication.', self.username)
                return
            parsed = [urlsplit(url) for url in urls]
            origins = {
                (link.scheme, link.hostname, link.port or {'https': 443, 'http': 80, 'ftp': 21}[link.scheme])
                for link in parsed
            }
            if len(origins) > 1:
                self._error('Use a separate authenticated download for each site.', self.urls)
                return

        self.payload = {
            'urls': urls,
            'folder': folder,
            'name': self.name.text().strip() if self.name.isEnabled() else '',
            'category': self.category.currentData(),
            'queue': self.queue.text().strip() or 'Main',
            'hold': mode == 1,
            'due': due,
            'username': username,
            'password': password,
        }
        super().accept()


class BrowserDownloadDialog(QDialog):
    """IDM-style Download File Info prompt for incoming browser downloads and links."""

    def __init__(self, settings, url: str, *, filename: str = '', expected_bytes: int | None = None,
                 page_url: str = '', queues: list[str] | None = None, default_queue: str = 'Browser',
                 is_takeover: bool = False, tones_fn=None, duplicate_check=None, drive_session=False, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.url = url
        self.page_url = page_url
        self.is_takeover = is_takeover
        self._expected_bytes = expected_bytes
        self._name_edited = False
        self.action = 'cancel'
        self.chosen_name = ''
        self.chosen_folder = ''
        self.chosen_category = ''
        self.chosen_queue = default_queue or 'Main'
        self.chosen_due = None
        self.disable_prompt = False
        self.allow_duplicates = False
        self._duplicate_check = duplicate_check
        self._duplicate = None
        self._probe_stop = Event()
        self._probe_queue: SimpleQueue = SimpleQueue()
        self._probe_timer = QTimer(self)
        self._probe_timer.setInterval(90)
        self._probe_timer.timeout.connect(self._poll_probe)

        self.setWindowTitle('Download File Info — VeloGet')
        self.setMinimumWidth(540)

        def _tones():
            if callable(tones_fn):
                return tones_fn()
            if parent is not None and hasattr(parent, 'surface'):
                return parent.surface.tones
            return colors(settings.appearance_mode, settings.glass_frost, getattr(settings, 'calibre_edition', 'ObsidianVermilion'))

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])

        initial_name = filename_for(url, filename)
        try:
            host = urlsplit(url).hostname or 'Direct URL'
        except ValueError:
            host = 'Direct URL'
        meta = (
            f'{format_bytes(expected_bytes)} · {host}' if expected_bytes
            else (f'Size unknown (chunked) · {host}' if is_takeover else f'Checking size… · {host}')
        )

        head = QHBoxLayout()
        head.setSpacing(SPACE['md'])
        self.preview_icon = FileIconWidget(_tones, size=40)
        self.preview_icon.set_file(initial_name, url)
        head.addWidget(self.preview_icon, 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(SPACE['xs'])
        titles.addWidget(_label('Download File Info', 'dialogTitle'))
        self.meta_label = _label(meta, 'dialogNote', wrap=True)
        titles.addWidget(self.meta_label)
        head.addLayout(titles, 1)
        body.addLayout(head)

        self.duplicate_label = _label('', 'banner', wrap=True)
        self.duplicate_label.hide()
        body.addWidget(self.duplicate_label)
        self.copy_check = QCheckBox('Download another copy and keep the original')
        self.copy_check.hide()
        body.addWidget(self.copy_check)

        form = _form()
        self.url_field = QLineEdit(url)
        self.url_field.setReadOnly(True)
        self.url_field.setCursorPosition(0)
        _field(form, 'URL', self.url_field)

        self.name_field = QLineEdit(initial_name)
        self.name_field.textEdited.connect(lambda _t: setattr(self, '_name_edited', True))
        self.name_field.textChanged.connect(lambda text: self.preview_icon.set_file(text.strip() or initial_name, url))
        _field(form, 'File &name', self.name_field)

        matching_rule = next((r for r in settings.category_rules if r.matches(url, initial_name)), None)
        detected_category = matching_rule.name if matching_rule is not None else category_for(initial_name)
        initial_folder = (
            (matching_rule.folder if matching_rule and matching_rule.folder else '')
            or getattr(settings, 'category_folders', {}).get(detected_category, '')
            or settings.folder
        )
        self.folder_field, picker = _folder_picker(self, initial_folder)
        _field(form, 'Save &to', self.folder_field, picker)
        self.disk_space_label = _label('', 'hint')
        form.addRow('', self.disk_space_label)
        self.folder_field.textChanged.connect(lambda _t: self._update_disk_space())
        self._update_disk_space()

        self.category_combo = QComboBox()
        self.category_combo.addItem('Automatic', '')
        for category in dict.fromkeys((*BUILTIN_CATEGORIES, *(rule.name for rule in settings.category_rules))):
            self.category_combo.addItem(category, category)
        if matching_rule is not None or detected_category != 'Other':
            idx = self.category_combo.findData(detected_category)
            if idx >= 0:
                self.category_combo.setCurrentIndex(idx)

        def _sync_category_folder():
            chosen = self.category_combo.currentData() or ''
            remembered = getattr(settings, 'category_folders', {}).get(chosen, '')
            if remembered:
                self.folder_field.setText(remembered)

        self.category_combo.currentIndexChanged.connect(_sync_category_folder)

        self.queue_combo = QComboBox()
        self.queue_combo.setEditable(True)
        q_choices = sorted({'Main', 'Browser', *(queues or ())}, key=str.casefold)
        self.queue_combo.addItems(q_choices)
        self.queue_combo.setCurrentText(self.chosen_queue)

        cq_row = QHBoxLayout()
        cq_row.setSpacing(SPACE['sm'])
        cq_row.addWidget(self.category_combo, 1)
        cq_row.addWidget(self.queue_combo, 1)
        self.category_combo.setAccessibleName('Category')
        self.queue_combo.setAccessibleName('Queue')
        cq_lbl = QLabel('Category / &Queue')
        cq_lbl.setBuddy(self.queue_combo)
        form.addRow(cq_lbl, cq_row)

        self.schedule_check = QCheckBox('Schedule start time (when downloading later)')
        form.addRow(self.schedule_check)
        future = QDateTime.currentDateTime().addSecs(3600)
        future.setTime(QTime(future.time().hour(), future.time().minute()))
        self.scheduled = QDateTimeEdit(future)
        self.scheduled.setDisplayFormat('yyyy-MM-dd HH:mm')
        self.scheduled.setCalendarPopup(True)
        self.scheduled.setAccessibleDescription('Local date and time, using a 24-hour clock')
        _field(form, 'Local date and ti&me', self.scheduled)
        form.setRowVisible(self.scheduled, False)
        self.schedule_check.toggled.connect(lambda checked: form.setRowVisible(self.scheduled, checked))
        body.addLayout(form)

        self.dont_ask = QCheckBox('Start links sent with Send link without asking next time')
        if drive_session:
            self.schedule_check.hide()
            body.addWidget(_label('Private Drive file. Keep the VeloGet browser tab open until the transfer ends. '
                                  'To restart an interrupted transfer, download again from Drive.', 'hint', wrap=True))
        elif is_takeover:
            body.addWidget(_label('VeloGet is handling this download. Cancel stops it in both apps.', 'hint', wrap=True))
        else:
            body.addWidget(self.dont_ask)

        self.status = _label('', 'banner', wrap=True)
        self.status.hide()
        body.addWidget(self.status)

        actions = QHBoxLayout()
        actions.setSpacing(SPACE['sm'])
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setAutoDefault(False)
        if is_takeover:
            self.cancel_btn.setToolTip('Cancel this download completely (also stops it in the browser)')
        self.cancel_btn.clicked.connect(self.reject)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        self.later_btn = QPushButton('Download Later')
        self.later_btn.setHidden(drive_session)
        self.later_btn.setAutoDefault(False)
        self.later_btn.clicked.connect(lambda: self._submit('later'))
        actions.addWidget(self.later_btn)
        self.start_btn = QPushButton('Start Download')
        self.start_btn.setObjectName('primary')
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(lambda: self._submit('start'))
        actions.addWidget(self.start_btn)
        body.addLayout(actions)
        self.start_btn.setFocus()
        self._check_duplicate()
        self.copy_check.toggled.connect(self._update_actions)
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(220)
        self._check_timer.timeout.connect(self._check_duplicate)
        for field in (self.name_field, self.folder_field):
            field.textChanged.connect(lambda _: self._check_timer.start())
        self._start_background_probe()

    def _update_actions(self):
        ready = self._duplicate is None or self.copy_check.isChecked()
        self.start_btn.setEnabled(ready)
        self.later_btn.setEnabled(ready)
        self.start_btn.setText('Download Copy' if self._duplicate else 'Start Download')
        self.cancel_btn.setText('Skip' if self._duplicate else 'Cancel')

    def _check_duplicate(self):
        if self._duplicate_check is None:
            return True
        try:
            matches = self._duplicate_check(
                [self.url], name=filename_for(self.url, self.name_field.text().strip()),
                folder=self.folder_field.text().strip(), category=self.category_combo.currentData() or '',
            )
        except (ValueError, OSError) as exc:
            self.status.setText(str(exc))
            self.status.show()
            return False
        match = matches[0] if matches else None
        if match != self._duplicate:
            previous = self._duplicate
            self._duplicate = match
            if not (previous and match and previous.job_id and previous.job_id == match.job_id
                    and previous.target == match.target):
                self.copy_check.setChecked(False)
            self.copy_check.setVisible(bool(match))
            self.duplicate_label.setVisible(bool(match))
            if match:
                reason = ('A file with this name already exists' if match.reason == 'disk'
                          else f'Already in VeloGet ({match.status.lower()})')
                self.duplicate_label.setText(f'{reason}\n{match.target}')
                self.cancel_btn.setFocus()
            self._update_actions()
        return not match or self.copy_check.isChecked()

    def _update_disk_space(self):
        text, ok = _free_space_info(self.folder_field.text(), self._expected_bytes)
        self.disk_space_label.setText(text)
        self.disk_space_label.setObjectName('hint' if ok else 'chronoAccent')
        self.disk_space_label.style().unpolish(self.disk_space_label)
        self.disk_space_label.style().polish(self.disk_space_label)
        self.disk_space_label.setVisible(bool(text))

    def _start_background_probe(self):
        # A browser takeover already passed its file check. Never reissue a
        # one-use link without the browser's session just to display its size.
        if self._expected_bytes is not None or self.is_takeover:
            return
        try:
            parts = urlsplit(self.url)
            if parts.scheme.lower() not in {'http', 'https'} or not parts.hostname or parts.port == 1:
                return
        except ValueError:
            return
        opts = DownloadOptions(proxy=self.settings.proxy, proxy_bypass=getattr(self.settings, 'proxy_bypass', ''))
        stop = self._probe_stop
        out = self._probe_queue
        def worker():
            try:
                out.put(probe_url_metadata(self.url, opts, stop))
            except Exception:
                out.put(None)
        Thread(target=worker, name='veloget-dlinfo-probe', daemon=True).start()
        self._probe_timer.start()

    def _poll_probe(self):
        try:
            meta = self._probe_queue.get_nowait()
        except Empty:
            return
        self._probe_timer.stop()
        try:
            host = urlsplit(self.url).hostname or 'Direct URL'
        except ValueError:
            host = 'Direct URL'
        if not meta:
            if not self.is_takeover:
                self.meta_label.setText(f'From {host}')
            return
        total = meta.get('total')
        if total is not None and total > 0:
            self._expected_bytes = total
            self._update_disk_space()
        size_txt = format_bytes(total) if total else ('Size unknown (chunked)' if self.is_takeover else 'Size unknown')
        res_txt = 'Resumable' if meta.get('resumable') else 'Single stream'
        self.meta_label.setText(f'{size_txt} · {res_txt} · {host}')
        if meta.get('filename') and not self._name_edited and not self.is_takeover:
            resolved = filename_for(self.url, meta['filename'])
            self.name_field.setText(resolved)
            self.preview_icon.set_file(resolved, self.url)

    def done(self, result):
        self._probe_stop.set()
        if self._probe_timer.isActive():
            self._probe_timer.stop()
        super().done(result)

    def _submit(self, chosen_action: str):
        try:
            folder = _folder_value(self.folder_field)
        except ValueError as error:
            self.status.setText(str(error))
            self.status.show()
            self.folder_field.setFocus()
            return
        raw_name = self.name_field.text().strip()
        clean_name = filename_for(self.url, raw_name)
        due = None
        if chosen_action == 'later' and self.schedule_check.isChecked():
            due = self.scheduled.dateTime().toMSecsSinceEpoch() / 1000
            if due <= time():
                self.status.setText('Choose a time in the future.')
                self.status.show()
                self.scheduled.setFocus()
                return
        if not self._check_duplicate():
            return
        self.allow_duplicates = self._duplicate is not None and self.copy_check.isChecked()
        self.action = chosen_action
        self.chosen_name = clean_name
        self.chosen_folder = folder
        self.chosen_category = self.category_combo.currentData() or ''
        self.chosen_queue = self.queue_combo.currentText().strip() or 'Main'
        self.chosen_due = due
        self.disable_prompt = self.dont_ask.isChecked()
        QDialog.accept(self)


class CategoryRulesDialog(QDialog):
    def __init__(self, rules, parent=None):
        super().__init__(parent)
        self.rules = rules
        self.setWindowTitle('Download categories')
        self.resize(760, 390)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        layout.setSpacing(SPACE['md'])
        _heading(layout, 'Download categories', 'The first matching rule applies. Enter an extension, a site, or both.')
        tester_row = QHBoxLayout()
        tester_row.setSpacing(SPACE['sm'])
        tester_row.addWidget(_label('Rule tester', 'chronoLabel'))
        self.rule_tester = QLineEdit()
        self.rule_tester.setPlaceholderText('Test any URL or filename (e.g. https://releases.ubuntu.com/ubuntu.iso)')
        tester_row.addWidget(self.rule_tester, 1)
        self.rule_result = _label('Default folder', 'chronoOk')
        tester_row.addWidget(self.rule_result)
        layout.addLayout(tester_row)
        self.rule_tester.textChanged.connect(self._test_rules)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName('Download category rules')
        self.table.setHorizontalHeaderLabels(['Category', 'Extensions', 'Site hostname', 'Destination folder'])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)
        for rule in rules:
            self._add_row((rule.name, ', '.join(rule.extensions), rule.host, rule.folder))

        actions = QHBoxLayout()
        for text, action in (
            ('Add rule', self._add_row), ('Choose folder', self._choose_folder),
            ('Move up', lambda: self._move(-1)), ('Move down', lambda: self._move(1)),
            ('Remove rule', self._remove),
        ):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(action)
            actions.addWidget(control)
        actions.addStretch()
        layout.addLayout(actions)
        self.notice = _label('', 'banner', wrap=True)
        self.notice.hide()
        layout.addWidget(self.notice)
        _buttons(self, layout, 'Save category rules')

    def _add_row(self, values=()):
        row = self.table.rowCount()
        if row >= 100:
            self.notice.setText('You can save up to 100 category rules.')
            self.notice.show()
            return
        self.table.insertRow(row)
        for column, value in enumerate(values or ('', '', '', '')):
            self.table.setItem(row, column, QTableWidgetItem(value))
        self.table.setCurrentCell(row, 0)

    def _choose_folder(self):
        row = self.table.currentRow()
        if row >= 0:
            item = self.table.item(row, 3)
            if folder := QFileDialog.getExistingDirectory(self, 'Choose a category folder', item.text()):
                item.setText(folder)

    def _move(self, direction):
        row = self.table.currentRow()
        other = row + direction
        if row < 0 or not 0 <= other < self.table.rowCount():
            return
        for column in range(self.table.columnCount()):
            first = self.table.takeItem(row, column)
            second = self.table.takeItem(other, column)
            self.table.setItem(other, column, first)
            self.table.setItem(row, column, second)
        self.table.setCurrentCell(other, 0)

    def _remove(self):
        if self.table.currentRow() >= 0:
            self.table.removeRow(self.table.currentRow())
        self._test_rules()

    def _test_rules(self):
        sample = self.rule_tester.text().strip()
        if not sample:
            self.rule_result.setText('Default folder')
            return
        url = sample if '://' in sample else f'https://example.invalid/{sample.lstrip("/")}'
        try:
            filename = Path(urlsplit(url).path).name or sample
        except ValueError:
            self.rule_result.setText('Invalid URL syntax')
            return
        for row in range(self.table.rowCount()):
            vals = [(self.table.item(row, col).text().strip() if self.table.item(row, col) else '') for col in range(4)]
            if not any(vals):
                continue
            try:
                rule = CategoryRule(*vals)
            except ValueError:
                continue
            if rule.matches(url, filename):
                self.rule_result.setText(f'Matches #{row + 1} → {rule.name}')
                return
        self.rule_result.setText('No custom rule match')

    def accept(self):
        rules = []
        for row in range(self.table.rowCount()):
            values = [self.table.item(row, column).text().strip() for column in range(self.table.columnCount())]
            if not any(values):
                continue
            try:
                rules.append(CategoryRule(*values))
            except ValueError as error:
                self.notice.setText(f'Rule {row + 1}. {error}')
                self.notice.show()
                self.table.setCurrentCell(row, 0)
                self.table.setFocus()
                return
        self.rules = rules
        super().accept()


class SpeedLimitDialog(QDialog):
    """Edit speed caps without changing settings until the caller applies them."""

    def __init__(self, settings, parent=None, *, job=None):
        super().__init__(parent)
        self.setWindowTitle('Speed limits')
        self.setMinimumWidth(460)
        self.limit_kib = settings.limit_kib
        self.global_limit_kib = settings.global_limit_kib
        self.turned_off = False
        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])
        _heading(body, 'Speed limits', job.name if job else 'Set the default rate for new and running downloads.')
        form = _form()
        self.inherit = None
        self.profile = None
        if job is None:
            self.profile = QComboBox()
            self.profile.addItem(f'Current  ·  {settings.concurrent} files × {settings.connections} connections', None)
            for name, concurrent, connections in (
                ('Quiet', 1, 2), ('Single stream', 1, 1), ('Balanced', 3, 8),
                ('Large file', 1, 16), ('Fast queue', 5, 8),
            ):
                self.profile.addItem(f'{name}  ·  {concurrent} files × {connections} connections',
                                     (concurrent, connections))
            _field(form, '&Transfer profile', self.profile)
            self.profile.setToolTip('Connection ceilings for new direct transfers. Host limits still apply.')
        if job is not None:
            self.inherit = QCheckBox('Use the default per-download limit')
            self.inherit.setChecked(job.speed_limit_kib is None)
            form.addRow(self.inherit)
        self.limit = _speed_control(settings.limit_kib if job is None or job.speed_limit_kib is None else job.speed_limit_kib)
        _field(form, '&This download' if job else '&Default per download', self.limit)
        if self.inherit is not None:
            self.limit.setDisabled(self.inherit.isChecked())
            self.inherit.toggled.connect(self.limit.setDisabled)
        self.global_limit = _speed_control(settings.global_limit_kib)
        self.global_limit.setAccessibleDescription('Shared by all downloads. Zero means unlimited.')
        _field(form, '&All downloads combined', self.global_limit)
        body.addLayout(form)
        body.addWidget(_label('Use 0 for unlimited. Direct download limits apply here. Set torrent limits in Torrents.', 'hint', wrap=True))
        self.turn_off_btn = QPushButton('Turn off limits (Unlimited)')
        self.turn_off_btn.setAutoDefault(False)
        self.turn_off_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.turn_off_btn.clicked.connect(self._turn_off_all)
        body.addWidget(self.turn_off_btn)
        body.addSpacing(4)
        _buttons(self, body, 'Apply limits')

    def _turn_off_all(self):
        self.turned_off = True
        if self.inherit is not None:
            self.inherit.setChecked(False)
        self.limit.setValue(0)
        self.global_limit.setValue(0)
        self.accept()

    def accept(self):
        self.limit_kib = self.limit.value()
        self.global_limit_kib = self.global_limit.value()
        super().accept()


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle('Settings')
        self.resize(680, 640)

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['lg'])
        _heading(body, 'Settings', 'Make VeloGet work the way you do.')
        self.tabs = QTabWidget()
        body.addWidget(self.tabs, 1)

        self.transfers_tab, transfers = self._tab('&Transfers')
        _section(transfers, 'Save and start', 'Choose the default destination and how new downloads open.')
        self.folder, picker = _folder_picker(self, settings.folder)
        _field(transfers, 'Default &folder', self.folder, picker)
        self.show_transfer_window = QCheckBox('Show progress for single downloads added in VeloGet')
        self.show_transfer_window.setChecked(getattr(settings, 'show_transfer_window', True))
        transfers.addRow(self.show_transfer_window)
        self.show_completion = QCheckBox('Show the completion window when &downloads finish')
        self.show_completion.setChecked(settings.show_completion)
        transfers.addRow(self.show_completion)
        self.scan_downloads = QCheckBox('Scan finished files before publishing')
        self.scan_downloads.setChecked(settings.scan_downloads)
        self.partial_folder, partial_row = _folder_picker(self, settings.partial_folder)
        self.partial_folder.setPlaceholderText('Alongside the destination')
        _field(transfers, 'Temporary parts folder', self.partial_folder, partial_row)
        self.scan_downloads.setToolTip('Use Microsoft Defender or a configured scanner.')
        transfers.addRow(self.scan_downloads)

        _section(transfers, 'Speed limits', 'Keep each file or the combined download traffic within a cap.')
        self.limit_kib = _speed_control(settings.limit_kib)
        self.limit = self.limit_kib
        _field(transfers, '&Per download', self.limit_kib)
        self.global_limit = _speed_control(settings.global_limit_kib)
        _field(transfers, '&All downloads combined', self.global_limit)
        self.global_limit.setAccessibleDescription('Shared by all downloads. Zero means unlimited.')
        transfers.addRow(_label('0 means unlimited. 1,024 KB/s equals 1 MB/s.', 'hint', wrap=True))

        _section(transfers, 'Connections and queue')
        self.concurrent = self._number(transfers, '&Simultaneous downloads', settings.concurrent, 1, 12)
        self.connections = self._number(transfers, '&Connections per download', settings.connections, 1, 32)
        self.host_connections = QPlainTextEdit('\n'.join(f'{host}={limit}' for host, limit in settings.host_connections.items()))
        self.host_connections.setMaximumHeight(72)
        self.host_connections.setPlaceholderText('downloads.example.org=1')
        self.host_connections.setAccessibleDescription('One hostname and maximum per line, separated by an equals sign.')
        _field(transfers, 'Connection limits by &host', self.host_connections)
        transfers.addRow(_label('Enter one hostname=limit per line (1–32). Applies when an HTTP(S) download starts or resumes.', 'hint', wrap=True))
        self.retries = self._number(transfers, 'Connection &retries', settings.retries, 0, 10)
        self.proxy = QLineEdit(settings.proxy)
        self.proxy.setPlaceholderText('http://proxy:8080 or socks5://127.0.0.1:1080')
        _field(transfers, 'HTTP(S) / SOCKS5 &proxy', self.proxy)
        self.proxy_bypass = QLineEdit(getattr(settings, 'proxy_bypass', ''))
        self.proxy_bypass.setPlaceholderText('localhost, 127.0.0.1, *.local, <local>')
        _field(transfers, 'Proxy &bypass hosts', self.proxy_bypass)
        self.queue_paused = QCheckBox('&Pause the queue')
        self.queue_paused.setChecked(settings.queue_paused)
        transfers.addRow(self.queue_paused)
        transfers.addRow(_label('Active downloads can finish while the queue is paused.', 'hint', wrap=True))

        _, limits = self._tab('&Queue limits')
        _section(limits, 'Retry failed downloads', 'Control how often queues try again after a download fails.')
        self.queue_retries = self._number(limits, 'Default &queue retries', settings.queue_retry_limit, 0, 10)
        limits.addRow(_label('Applies to queues without their own scheduler rule.', 'hint', wrap=True))
        _section(limits, 'Rolling data allowance', 'Share a data budget across all downloads over a rolling window.')
        self.quota_mib = self._number(limits, 'Shared data &allowance', settings.quota_mib, 0, 2_147_483_647)
        self.quota_mib.setSuffix(' MB')
        self.quota_mib.setSpecialValueText('Unlimited')
        self.quota_minutes = self._number(limits, 'Rolling &window', settings.quota_minutes, 1, 10_080)
        self.quota_minutes.setSuffix(' min')
        self.quota_minutes.setEnabled(self.quota_mib.value() > 0)
        self.quota_mib.valueChanged.connect(lambda limit: self.quota_minutes.setEnabled(limit > 0))
        limits.addRow(_label('VeloGet waits for available allowance and resumes automatically. Speed caps still apply.', 'hint', wrap=True))

        self.appearance_tab, appearance = self._tab('&Appearance')
        _section(appearance, 'Color and glass', 'Choose a theme and tune the translucency of VeloGet’s panels.')
        self.appearance = QComboBox()
        self.appearance.addItem('Follow System', 'system')
        self.appearance.addItem('Light (Porcelain Glass)', 'light')
        self.appearance.addItem('Dark (Obsidian Glass)', 'dark')
        self.appearance.setCurrentIndex(max(0, self.appearance.findData(settings.appearance_mode)))
        _field(appearance, '&Color mode', self.appearance)
        self.edition = QComboBox()
        for ed_key, ed_meta in CALIBRE_EDITIONS.items():
            self.edition.addItem(ed_meta['label'], ed_key)
        self.edition.setCurrentIndex(max(0, self.edition.findData(getattr(settings, 'calibre_edition', 'ObsidianVermilion'))))
        _field(appearance, 'Calibre &edition', self.edition)
        self.frost = QSlider(Qt.Orientation.Horizontal)
        self.frost.setRange(0, 100)
        self.frost.setValue(settings.glass_frost)
        self.frost.setAccessibleName('Glass frost')
        frost_value = _label(f'{self.frost.value()}%', 'hint')
        frost_value.setMinimumWidth(38)
        self.frost.valueChanged.connect(lambda value: frost_value.setText(f'{value}%'))
        frost_row = QHBoxLayout()
        frost_row.addWidget(self.frost, 1)
        frost_row.addWidget(frost_value)
        _field(appearance, '&Glass frost', self.frost, frost_row)
        appearance.addRow(_label('Move right for more opaque panels. Windows acrylic follows the desktop behind VeloGet.', 'hint', wrap=True))
        self.appearance.currentIndexChanged.connect(self._preview_theme)
        self.edition.currentIndexChanged.connect(self._preview_theme)
        self.frost.valueChanged.connect(self._preview_theme)
        self._preview_theme()

        self.integration_tab, integration = self._tab('&Integration')
        self.logins = QComboBox()
        self.logins.addItems(settings.login_origins)
        self.forgotten_origins = []
        forget_login = QPushButton('Forget')
        forget_login.setEnabled(self.logins.count() > 0)
        def forget_selected():
            self.forgotten_origins.append(self.logins.currentText())
            self.logins.removeItem(self.logins.currentIndex())
            forget_login.setEnabled(self.logins.count() > 0)
        forget_login.clicked.connect(forget_selected)
        login_row = QHBoxLayout()
        login_row.addWidget(self.logins, 1)
        login_row.addWidget(forget_login)
        _field(integration, 'Saved site logins', self.logins, login_row)
        self.signin = QCheckBox('Start in the notification area at Windows sign-in')
        self.signin.setChecked(settings.start_at_signin)
        integration.addRow(self.signin)
        self.close_to_tray = QCheckBox('Keep running in system tray when closing the window')
        self.close_to_tray.setChecked(getattr(settings, 'close_to_tray', True))
        integration.addRow(self.close_to_tray)
        self.update_mode = QComboBox()
        self.update_mode.addItem('Check only when I ask', 'manual')
        self.update_mode.addItem('Notify me of new releases', 'notify')
        self.update_mode.addItem('Download updates and ask before installing', 'download')
        self.update_mode.addItem('Download and install when I quit', 'install')
        self.update_mode.setCurrentIndex(self.update_mode.findData(settings.update_mode))
        _field(integration, 'VeloGet &updates', self.update_mode)
        integration.addRow(_label(
            'VeloGet checks GitHub at most once every 24 hours automatically. '
            'Closing to the tray keeps VeloGet running. Choose Quit to exit.', 'hint', wrap=True))
        self.completion_sound = QLineEdit(settings.completion_sound)
        self.completion_sound.setPlaceholderText('Optional WAV file')
        _field(integration, 'Completion sound', self.completion_sound)
        self.scanner = QLineEdit(settings.scan_executable)
        self.scanner.setPlaceholderText('Microsoft Defender (default)')
        _field(integration, 'Antivirus executable', self.scanner)
        self.scanner_args = QPlainTextEdit(settings.scan_arguments or '{file}')
        self.scanner_args.setMaximumHeight(65)
        _field(integration, 'Scanner arguments', self.scanner_args)
        integration.addRow(_label('One argument per line. Put {file} on its own line. Exit code 0 clears the file.', 'hint', wrap=True))
        _section(integration, 'Capture links', 'Add links from your clipboard or the VeloGet browser extension.')
        self.clipboard = QCheckBox('Watch the &clipboard for download links')
        self.clipboard.setChecked(settings.clipboard)
        integration.addRow(self.clipboard)
        self.clipboard_files_only = QCheckBox('Only prompt for direct &file or stream links (ignore webpages)')
        self.clipboard_files_only.setChecked(getattr(settings, 'clipboard_files_only', True))
        self.clipboard_files_only.setEnabled(settings.clipboard)
        self.clipboard.toggled.connect(self.clipboard_files_only.setEnabled)
        integration.addRow(self.clipboard_files_only)
        self.bridge_enabled = QCheckBox('Enable the local &browser connection')
        self.bridge_enabled.setChecked(settings.bridge_enabled)
        integration.addRow(self.bridge_enabled)
        integration.addRow(_label('Captured downloads always open Download File Info before they start.', 'hint', wrap=True))
        self.confirm_browser_downloads = QCheckBox('Also ask before starting a single link sent with &Send link')
        self.confirm_browser_downloads.setChecked(getattr(settings, 'confirm_browser_downloads', True))
        integration.addRow(self.confirm_browser_downloads)
        integration.addRow(_label('Enter the same token in the VeloGet browser extension. Local port 8769.', 'hint', wrap=True))

        self.token = QLineEdit(settings.bridge_token)
        self.token.setReadOnly(True)
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.copy_token = QPushButton('Copy')
        self.copy_token.setAccessibleName('Copy browser token')
        self.copy_token.setAutoDefault(False)
        self.copy_token.clicked.connect(self._copy_token)
        new_token = QPushButton('Generate new')
        new_token.setAccessibleName('Generate a new browser token')
        new_token.setAutoDefault(False)
        new_token.clicked.connect(self._generate_token)
        token_row = QHBoxLayout()
        token_row.addWidget(self.token, 1)
        token_row.addWidget(self.copy_token)
        token_row.addWidget(new_token)
        _field(integration, 'Browser to&ken', self.token, token_row)
        self.token_notice = _label('', 'hint', wrap=True)
        self.token_notice.hide()
        integration.addRow(self.token_notice)

        self.status = _label('', 'banner', wrap=True)
        self.status.hide()
        body.addWidget(self.status)
        _buttons(self, body, 'Save settings')

    def _tab(self, name):
        tab = QWidget()
        tab.setObjectName('settingsPage')
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setObjectName('settingsScroll')
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName('settingsContent')
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(20, 8, 20, 20)
        form = _form()
        form.setVerticalSpacing(12)
        content_layout.addLayout(form)
        content_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll)
        self.tabs.addTab(tab, name)
        return tab, form

    @staticmethod
    def _number(form, label, value, minimum, maximum):
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        _field(form, label, spin)
        return spin

    def _preview_theme(self):
        mode = self.appearance.currentData()
        ed = self.edition.currentData() or 'ObsidianVermilion'
        self.preview_tones = colors(mode, self.frost.value(), ed)
        self.setStyleSheet(styles(self.preview_tones))
        self.setProperty('orbitPreviewMode', f'{mode}:{self.frost.value()}:{ed}')

    def _copy_token(self):
        QApplication.clipboard().setText(self.token.text())
        self.token_notice.setText('Browser token copied.')
        self.token_notice.show()

    def _generate_token(self):
        self.token.setText(uuid4().hex + uuid4().hex)
        self.token_notice.setText('Save settings to activate this token, then update the browser extension.')
        self.token_notice.show()

    def _error(self, message, tab, control):
        self.status.setText(message)
        self.status.show()
        self.tabs.setCurrentWidget(tab)
        control.setFocus()

    def accept(self):
        try:
            folder = _folder_value(self.folder)
        except ValueError as error:
            self._error(str(error), self.transfers_tab, self.folder)
            return

        host_connections = {}
        try:
            for number, line in enumerate(self.host_connections.toPlainText().splitlines(), 1):
                if not line.strip():
                    continue
                host, _, raw_limit = line.partition('=')
                try:
                    host, limit = connection_host(host), int(raw_limit)
                except ValueError:
                    raise ValueError(f'Line {number}: enter a hostname=limit, such as downloads.example.org=1.') from None
                if not 1 <= limit <= 32:
                    raise ValueError(f'Line {number}: use a connection limit from 1 to 32.')
                if host in host_connections:
                    raise ValueError(f'Line {number}: the hostname already has a connection limit.')
                if len(host_connections) == 100:
                    raise ValueError('Enter up to 100 hostname limits.')
                host_connections[host] = limit
        except ValueError as error:
            self._error(str(error), self.transfers_tab, self.host_connections)
            return

        proxy = self.proxy.text().strip()
        if proxy:
            try:
                proxy = validate_proxy_url(proxy)
            except ValueError as error:
                self._error(str(error), self.transfers_tab, self.proxy)
                return

        token = self.token.text()
        scanner = self.scanner.text().strip()
        partial = self.partial_folder.text().strip()
        if partial:
            partial_path = Path(partial)
            if (not _is_local_drive_path(partial) or partial_path.is_symlink() or partial_path.is_junction()
                    or (partial_path.exists() and not partial_path.is_dir())):
                self._error('Enter an absolute local folder for new transfers.', self.transfers_tab, self.partial_folder)
                return
        sound = self.completion_sound.text().strip()
        if scanner:
            scanner_path = Path(scanner)
            if (not _is_local_drive_path(scanner) or scanner_path.is_symlink() or scanner_path.is_junction()
                    or not scanner_path.is_file() or scanner_path.suffix.lower() != '.exe'
                    or self.scanner_args.toPlainText().splitlines().count('{file}') != 1):
                self._error('Choose an existing local scanner EXE and include one {file} argument.', self.integration_tab, self.scanner)
                return
        if sound:
            sound_path = Path(sound)
            if (not _is_local_drive_path(sound) or sound_path.is_symlink() or sound_path.is_junction()
                    or sound_path.suffix.lower() != '.wav' or not sound_path.is_file()):
                self._error('Enter the full local path to an existing WAV file.', self.integration_tab, self.completion_sound)
                return
        if self.bridge_enabled.isChecked() and (not 1 <= len(token) <= 512 or any(not 33 <= ord(c) <= 126 for c in token)):
            self._error('Generate a new browser token before enabling the connection.', self.integration_tab, self.token)
            return

        self.settings = replace(
            self.settings,
            folder=folder,
            concurrent=self.concurrent.value(),
            connections=self.connections.value(),
            host_connections=host_connections,
            limit_kib=self.limit_kib.value(),
            global_limit_kib=self.global_limit.value(),
            retries=self.retries.value(),
            queue_retry_limit=self.queue_retries.value(),
            quota_mib=self.quota_mib.value(),
            quota_minutes=self.quota_minutes.value(),
            proxy=proxy,
            proxy_bypass=self.proxy_bypass.text().strip(),
            clipboard=self.clipboard.isChecked(),
            clipboard_files_only=self.clipboard_files_only.isChecked(),
            bridge_enabled=self.bridge_enabled.isChecked(),
            confirm_browser_downloads=self.confirm_browser_downloads.isChecked(),
            bridge_token=token,
            show_completion=self.show_completion.isChecked(),
            scan_downloads=self.scan_downloads.isChecked(),
            scan_executable=scanner, scan_arguments=self.scanner_args.toPlainText(),
            start_at_signin=self.signin.isChecked(),
            close_to_tray=self.close_to_tray.isChecked(),
            update_mode=self.update_mode.currentData(),
            completion_sound=sound,
            partial_folder=partial,
            show_transfer_window=self.show_transfer_window.isChecked(),
            appearance_mode=self.appearance.currentData(),
            calibre_edition=self.edition.currentData() or 'ObsidianVermilion',
            glass_frost=self.frost.value(),
            queue_paused=self.queue_paused.isChecked(),
        )
        super().accept()


def _discover_page(result, url, extensions, depth):
    try:
        result.put((discover(url, extensions, depth), ''))
    except ValueError as error:
        result.put(([], str(error)))
    except Exception:
        result.put(([], 'VeloGet could not scan the page. Check the URL and try again.'))


class PageDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.links = []
        self.setWindowTitle('Find page links')
        self.resize(660, 490)

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])
        _heading(body, 'Find page links', 'Scan a public web page for downloadable files, then choose which links to add.')

        form = _form()
        self.url = QLineEdit()
        self.url.setPlaceholderText('https://example.com/downloads')
        _field(form, 'Page &URL', self.url)
        self.extensions = QLineEdit()
        self.extensions.setPlaceholderText('Optional · zip, pdf, mp4')
        _field(form, 'File &extensions', self.extensions)
        self.depth = QSpinBox()
        self.depth.setRange(0, 3)
        self.depth.setSpecialValueText('This page only')
        self.depth.setAccessibleDescription('Follow links up to three levels on the same site')
        self.scan_button = QPushButton('&Find links')
        self.scan_button.setAutoDefault(False)
        self.scan_button.clicked.connect(self._scan)
        scan_controls = QHBoxLayout()
        scan_controls.addWidget(self.depth, 1)
        scan_controls.addWidget(self.scan_button)
        _field(form, 'Search &depth', self.depth, scan_controls)
        body.addLayout(form)

        self.status = _label('Results will appear here.', 'muted', wrap=True)
        body.addWidget(self.status)
        self.results = QListWidget()
        self.results.setAccessibleName('Discovered download links')
        self.results.setAccessibleDescription('Press Space to check or uncheck the current link')
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.results.itemChanged.connect(self._update_selection)
        body.addWidget(self.results, 1)

        controls = QHBoxLayout()
        self.select_all = QPushButton('Select &all')
        self.clear = QPushButton('C&lear selection')
        for button, state in ((self.select_all, Qt.CheckState.Checked), (self.clear, Qt.CheckState.Unchecked)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, state=state: self._set_selection(state))
            controls.addWidget(button)
        controls.addStretch()
        self.selected = _label('', 'hint')
        controls.addWidget(self.selected)
        body.addLayout(controls)

        self.use_button = _buttons(self, body, 'Use selected links')
        self._update_selection()
        self.url.returnPressed.connect(self._scan)
        self.extensions.returnPressed.connect(self._scan)
        self.url.setFocus()
        self._pending = SimpleQueue()
        self._timer = QTimer(self)
        self._timer.setInterval(70)
        self._timer.timeout.connect(self._read_scan)
        self.finished.connect(self._end_scan)

    def _scan(self):
        if self._timer.isActive():
            return
        url = self.url.text().strip()
        if not url:
            self.status.setText('Enter the URL of the page you want to scan.')
            self.url.setFocus()
            return
        self.results.clear()
        self._update_selection()
        self.status.setText('Scanning the page…')
        for control in (self.url, self.extensions, self.depth, self.scan_button):
            control.setEnabled(False)
        self._pending = SimpleQueue()
        Thread(target=_discover_page, args=(self._pending, url, self.extensions.text().strip(), self.depth.value()),
               name='wayline-page-discovery', daemon=True).start()
        self._timer.start()

    def _read_scan(self):
        try:
            links, error = self._pending.get_nowait()
        except Empty:
            return
        self._end_scan()
        if error:
            self.status.setText(error)
            self.url.setFocus()
            return
        self.results.blockSignals(True)
        for link in links:
            item = QListWidgetItem(link, self.results)
            item.setToolTip(f'<qt>{escape(link)}</qt>')
            item.setCheckState(Qt.CheckState.Checked)
        self.results.blockSignals(False)
        self._update_selection()
        if links:
            self.status.setText(f'Found {len(links)} link{"s" if len(links) != 1 else ""}.')
            self.results.setCurrentRow(0)
            self.results.setFocus()
        else:
            self.status.setText('No downloadable links found. Try different file extensions or a wider search depth.')
            self.url.setFocus()

    def _end_scan(self):
        if self._timer.isActive():
            self._timer.stop()
            for control in (self.url, self.extensions, self.depth, self.scan_button):
                control.setEnabled(True)

    def _set_selection(self, state):
        self.results.blockSignals(True)
        for index in range(self.results.count()):
            self.results.item(index).setCheckState(state)
        self.results.blockSignals(False)
        self._update_selection()

    def _checked_links(self):
        return [self.results.item(index).text() for index in range(self.results.count())
                if self.results.item(index).checkState() == Qt.CheckState.Checked]

    def _update_selection(self):
        count = len(self._checked_links())
        self.selected.setText(f'{count} selected' if self.results.count() else '')
        self.select_all.setEnabled(count < self.results.count())
        self.clear.setEnabled(count > 0)
        self.use_button.setEnabled(count > 0)

    def accept(self):
        self.links = self._checked_links()
        if self.links:
            super().accept()



class JobPropertiesDialog(QDialog):
    """Editable download properties, server metadata, ZIP preview, and SHA-256 checksum."""

    def __init__(self, job, settings, queues, parent=None):
        super().__init__(parent)
        self.job = job
        self.setWindowTitle(f'Properties — {job.name}')
        self.resize(620, 520)

        def _tones():
            if parent is not None and hasattr(parent, 'surface'):
                return parent.surface.tones
            return colors(settings.appearance_mode, settings.glass_frost, getattr(settings, 'calibre_edition', 'ObsidianVermilion'))

        body = QVBoxLayout(self)
        body.setContentsMargins(24, 20, 24, 20)
        body.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        icon = FileIconWidget(_tones, size=40)
        icon.set_file(job.name, job.url)
        head.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        tcol = QVBoxLayout()
        tcol.setSpacing(2)
        tcol.addWidget(_label(job.name, 'dialogTitle', wrap=True))
        resume_txt = ('Yes (Byte-Range Verified)' if job.resumable is True
                      else 'Single stream' if job.resumable is False else 'Not yet probed')
        tcol.addWidget(_label(f'{job.status} · {format_bytes(job.total)} · Resume: {resume_txt}', 'dialogNote', wrap=True))
        head.addLayout(tcol, 1)
        body.addLayout(head)

        form = _form()
        url_field = QLineEdit(job.url)
        url_field.setReadOnly(True)
        _field(form, 'Source URL', url_field)

        dest_field = QLineEdit(job.target)
        dest_field.setReadOnly(True)
        _field(form, 'Saved path', dest_field)

        self.queue_combo = QComboBox()
        self.queue_combo.setEditable(True)
        self.queue_combo.addItems(sorted({'Main', *queues, job.queue}, key=str.casefold))
        self.queue_combo.setCurrentText(job.queue)
        _field(form, '&Queue', self.queue_combo)

        self.cat_combo = QComboBox()
        self.cat_combo.setEditable(True)
        self.cat_combo.addItems(list(dict.fromkeys((*BUILTIN_CATEGORIES, job.category))))
        self.cat_combo.setCurrentText(job.category)
        _field(form, '&Category', self.cat_combo)

        self.inherit_cap = QCheckBox('Use default per-download speed limit')
        self.inherit_cap.setChecked(job.speed_limit_kib is None)
        form.addRow(self.inherit_cap)
        self.cap_spin = _speed_control(settings.limit_kib if job.speed_limit_kib is None else job.speed_limit_kib)
        self.cap_spin.setDisabled(self.inherit_cap.isChecked())
        self.inherit_cap.toggled.connect(self.cap_spin.setDisabled)
        _field(form, '&Per-file speed cap', self.cap_spin)

        meta_bits = []
        if getattr(job, 'etag', ''):
            meta_bits.append(f'ETag: {job.etag}')
        if getattr(job, 'last_modified', ''):
            meta_bits.append(f'Modified: {job.last_modified}')
        meta_field = QLineEdit(' · '.join(meta_bits) if meta_bits else 'No validator recorded yet')
        meta_field.setReadOnly(True)
        _field(form, 'Server validator', meta_field)

        self.hash_algo = QComboBox()
        self.hash_algo.addItems(['SHA-256', 'SHA-512', 'SHA-1', 'MD5'])
        self.checksum_field = QLineEdit()
        self.checksum_field.setReadOnly(True)
        self.checksum_field.setPlaceholderText('Click Compute to verify file integrity')
        self.calc_btn = QPushButton('Compute')
        self.calc_btn.setAutoDefault(False)
        self.copy_hash_btn = QPushButton('Copy')
        self.copy_hash_btn.setAutoDefault(False)
        self.copy_hash_btn.setEnabled(False)
        self.copy_hash_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.checksum_field.text()))
        target_path = Path(job.target)
        can_hash = (
            job.status == 'Completed'
            and not target_path.is_symlink()
            and not target_path.is_junction()
            and target_path.is_file()
        )
        self._can_hash = can_hash
        self.calc_btn.setEnabled(can_hash)
        self._sha_stop = Event()
        self._sha_queue = SimpleQueue()
        self._sha_timer = QTimer(self)
        self._sha_timer.setInterval(70)
        self._sha_timer.timeout.connect(self._poll_sha)
        self.finished.connect(lambda _result: self._cancel_sha())
        self.calc_btn.clicked.connect(self._start_sha)
        sha_row = QHBoxLayout()
        sha_row.addWidget(self.hash_algo)
        sha_row.addWidget(self.checksum_field, 1)
        sha_row.addWidget(self.calc_btn)
        sha_row.addWidget(self.copy_hash_btn)
        _field(form, 'File checksum', self.checksum_field, sha_row)

        self.expected_hash = QLineEdit()
        self.expected_hash.setPlaceholderText('Paste expected checksum to auto-verify…')
        self.hash_match_label = _label('', 'hint')
        self.hash_match_label.hide()
        self.expected_hash.textChanged.connect(self._compare_hashes)
        self.checksum_field.textChanged.connect(self._compare_hashes)
        self.hash_algo.currentIndexChanged.connect(lambda _i: self._reset_hash())
        verify_row = QHBoxLayout()
        verify_row.addWidget(self.expected_hash, 1)
        verify_row.addWidget(self.hash_match_label)
        _field(form, 'Verify against', self.expected_hash, verify_row)

        self.notes = QPlainTextEdit(getattr(job, 'notes', '') or '')
        self.notes.setMaximumHeight(74)
        self.notes.setPlaceholderText('Optional description or notes for this download…')
        _field(form, '&Notes', self.notes)
        body.addLayout(form)

        if (job.url.lower().startswith(('http://', 'https://'))
                and job.url.lower().split('?', 1)[0].endswith('.zip')):
            zip_btn = QPushButton('Preview remote ZIP contents…')
            zip_btn.setAutoDefault(False)

            def open_zip():
                from archive_dialog import ArchiveDialog
                from transfer import DownloadOptions
                opts = DownloadOptions(proxy=settings.proxy, proxy_bypass=getattr(settings, 'proxy_bypass', ''))
                ArchiveDialog(job.url, opts, self).exec()

            zip_btn.clicked.connect(open_zip)
            body.addWidget(zip_btn, 0, Qt.AlignmentFlag.AlignLeft)

        body.addStretch(1)
        _buttons(self, body, 'Save properties')

    def _reset_hash(self):
        self._cancel_sha()
        self.checksum_field.clear()
        self.copy_hash_btn.setEnabled(False)
        self.calc_btn.setEnabled(self._can_hash)
        self._compare_hashes()

    def _compare_hashes(self):
        actual = self.checksum_field.text().strip().lower()
        expected = self.expected_hash.text().strip().lower()
        is_hex = bool(actual) and all(ch in '0123456789abcdef' for ch in actual) and len(actual) >= 32
        self.copy_hash_btn.setEnabled(is_hex)
        if not expected or not is_hex:
            self.hash_match_label.hide()
            return
        matched = actual == expected
        self.hash_match_label.setText('✓ Verified match' if matched else '✗ Mismatch')
        self.hash_match_label.setObjectName('chronoOk' if matched else 'chronoAccent')
        self.hash_match_label.style().unpolish(self.hash_match_label)
        self.hash_match_label.style().polish(self.hash_match_label)
        self.hash_match_label.show()

    def _start_sha(self):
        if self._sha_timer.isActive():
            return
        target = Path(self.job.target)
        if target.is_symlink() or target.is_junction() or not target.is_file():
            self.checksum_field.setText('Error: Saved path is not a regular file.')
            return
        algo_name = self.hash_algo.currentText()
        algo_key = algo_name.lower().replace('-', '')
        self.calc_btn.setEnabled(False)
        self.copy_hash_btn.setEnabled(False)
        self.checksum_field.setText(f'Computing {algo_name}…')
        self._sha_stop = Event()
        self._sha_queue = SimpleQueue()
        stop = self._sha_stop
        out = self._sha_queue

        def worker():
            import hashlib
            digest = hashlib.new(algo_key)
            try:
                if target.is_symlink() or target.is_junction() or not target.is_file():
                    out.put(('Error: Saved path is not a regular file.', False))
                    return
                with target.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        if stop.is_set():
                            return
                        digest.update(block)
                if not stop.is_set():
                    out.put((digest.hexdigest(), True))
            except OSError as err:
                if not stop.is_set():
                    out.put((f'Error: {err}', True))

        Thread(target=worker, name='wayline-sha256', daemon=True).start()
        self._sha_timer.start()

    def _poll_sha(self):
        try:
            text, reenable = self._sha_queue.get_nowait()
        except Empty:
            return
        self._sha_timer.stop()
        self.checksum_field.setText(text)
        self.calc_btn.setEnabled(reenable)

    def _cancel_sha(self):
        self._sha_stop.set()
        if self._sha_timer.isActive():
            self._sha_timer.stop()

    def accept(self):
        self.job.queue = self.queue_combo.currentText().strip() or 'Main'
        self.job.category = self.cat_combo.currentText().strip() or 'Other'
        self.job.speed_limit_kib = None if self.inherit_cap.isChecked() else self.cap_spin.value()
        self.job.notes = self.notes.toPlainText().strip()[:400]
        super().accept()


class ShutdownCountdownDialog(QDialog):
    """30-second cancellable confirmation before executing a queue's shutdown action."""

    def __init__(self, queue_name: str, seconds: int = 30, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Queue complete — Shutting down')
        self.setMinimumWidth(420)
        self._remaining = max(1, int(seconds))

        body = QVBoxLayout(self)
        body.setContentsMargins(24, 20, 24, 20)
        body.setSpacing(12)
        body.addWidget(_label(f'Queue "{queue_name}" finished', 'dialogTitle'))
        self.countdown = _label(f'Shutting down Windows in {self._remaining} seconds…', 'dialogNote', wrap=True)
        body.addWidget(self.countdown)

        buttons = QDialogButtonBox()
        cancel_btn = buttons.addButton('Cancel shutdown', QDialogButtonBox.ButtonRole.RejectRole)
        now_btn = buttons.addButton('Shut down now', QDialogButtonBox.ButtonRole.AcceptRole)
        now_btn.setObjectName('primary')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        body.addWidget(buttons)
        cancel_btn.setFocus()

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self):
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer.stop()
            self.accept()
        else:
            self.countdown.setText(f'Shutting down Windows in {self._remaining} seconds…')

    def done(self, result):
        self._timer.stop()
        super().done(result)


class HlsQualityDialog(QDialog):
    """Fetch unencrypted HLS master variants asynchronously and let the user pick a quality."""

    def __init__(self, url: str, options, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Choose video quality — VeloGet')
        self.setMinimumWidth(460)
        self.selected_url = ''
        self._stop = Event()
        self._queue: SimpleQueue = SimpleQueue()

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])
        _heading(body, 'Choose video quality', url)

        self.status_label = _label('Inspecting playlist variants…', 'hint', wrap=True)
        body.addWidget(self.status_label)

        self.list_widget = QListWidget()
        self.list_widget.setMinimumHeight(170)
        self.list_widget.itemDoubleClicked.connect(lambda _item: self.accept())
        body.addWidget(self.list_widget)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_btn.setText('Use selected quality')
        self.ok_btn.setObjectName('primary')
        self.ok_btn.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        body.addWidget(buttons)

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

        def worker():
            from hls import probe_hls_variants
            try:
                variants = probe_hls_variants(url, options, self._stop)
                self._queue.put((variants, ''))
            except Exception as exc:
                self._queue.put(([], str(exc)))

        Thread(target=worker, name='veloget-hls-probe', daemon=True).start()

    def _poll(self):
        try:
            variants, error = self._queue.get_nowait()
        except Empty:
            return
        self._timer.stop()
        if error:
            self.status_label.setText(error)
            return
        if not variants:
            self.status_label.setText('No playable unencrypted quality variants were found.')
            return
        self.status_label.setText(f'Found {len(variants)} stream' + ('' if len(variants) == 1 else 's') + '. Pick a quality to download:')
        for variant in variants:
            item = QListWidgetItem(variant.label or variant.url)
            item.setData(Qt.ItemDataRole.UserRole, variant.url)
            self.list_widget.addItem(item)
        self.list_widget.setCurrentRow(0)
        self.ok_btn.setEnabled(True)

    def _stop_probe(self):
        self._stop.set()
        if self._timer.isActive():
            self._timer.stop()

    def reject(self):
        self._stop_probe()
        super().reject()

    def closeEvent(self, event):
        self._stop_probe()
        super().closeEvent(event)

    def accept(self):
        current = self.list_widget.currentItem()
        if current is None:
            return
        self.selected_url = current.data(Qt.ItemDataRole.UserRole) or ''
        self._stop_probe()
        super().accept()


class RefreshLinkDialog(QDialog):
    """Renew an expired download address while preserving verified partial bytes."""

    def __init__(self, job, parent=None, *, bridge_active: bool = False):
        super().__init__(parent)
        self.setWindowTitle('Refresh download address — VeloGet')
        self.setMinimumWidth(520)
        self.new_url = ''
        self.auto_resume = True

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])
        partial_note = (
            f'{job.name} — {format_bytes(job.received)} downloaded; verified chunks will resume cleanly.'
            if job.received > 0 else f'{job.name} — Enter the new download URL to continue.'
        )
        _heading(body, 'Refresh download address', partial_note)

        if job.error:
            body.addWidget(_label(job.error, 'dialogNote', wrap=True))

        body.addWidget(_label('New download URL', 'sectionHeading'))
        url_row = QHBoxLayout()
        url_row.setSpacing(6)
        self.url_edit = QLineEdit(job.url)
        self.url_edit.selectAll()
        url_row.addWidget(self.url_edit, 1)
        paste_btn = QPushButton('Paste clipboard')
        paste_btn.setAutoDefault(False)
        paste_btn.clicked.connect(self._paste_clipboard)
        url_row.addWidget(paste_btn)
        body.addLayout(url_row)

        safe_page = sanitize_source_page(getattr(job, 'source_page', ''))
        if safe_page:
            page_row = QHBoxLayout()
            page_row.setSpacing(8)
            page_hint = _label(f'Source webpage: {safe_page}', 'hint', wrap=True)
            page_row.addWidget(page_hint, 1)
            open_page = QPushButton('Open webpage')
            open_page.setAutoDefault(False)
            open_page.clicked.connect(lambda _c=False, target=safe_page: QDesktopServices.openUrl(QUrl(target)))
            page_row.addWidget(open_page)
            body.addLayout(page_row)

        if bridge_active:
            body.addWidget(_label(
                'Tip: While this dialog is open, sending a replacement link from the VeloGet browser '
                'extension will automatically apply it and resume this download.',
                'hint', wrap=True,
            ))

        self.auto_check = QCheckBox('Automatically start/resume download after saving')
        self.auto_check.setChecked(True)
        body.addWidget(self.auto_check)

        self.error_label = _label('', 'banner', wrap=True)
        self.error_label.hide()
        body.addWidget(self.error_label)

        _buttons(self, body, 'Update && Resume')

    def _paste_clipboard(self):
        text = QApplication.clipboard().text().strip()
        if text:
            self.url_edit.setText(text)

    def accept(self):
        try:
            self.new_url = validate_url(self.url_edit.text())
        except ValueError as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
            return
        self.auto_resume = self.auto_check.isChecked()
        super().accept()


class AboutDialog(QDialog):
    """Display VeloGet version, authorship, license, and runtime details."""

    def __init__(self, version: str, icon_path: Path, parent=None):
        super().__init__(parent)
        self.setWindowTitle('About VeloGet')
        self.setMinimumWidth(450)

        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])

        header = QHBoxLayout()
        header.setSpacing(SPACE['lg'])
        icon_lbl = QLabel()
        icon_lbl.setPixmap(QIcon(str(icon_path)).pixmap(64, 64))
        icon_lbl.setFixedSize(64, 64)
        header.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        titles = QVBoxLayout()
        titles.setSpacing(3)
        titles.addWidget(_label('VeloGet', 'dialogTitle'))
        titles.addWidget(_label(f'Version {version} (Windows x64)', 'chronoAccent'))
        titles.addWidget(_label('Fast, open-source multi-segment download manager for Windows.', 'dialogNote', wrap=True))
        header.addLayout(titles, 1)
        body.addLayout(header)

        meta = QFormLayout()
        meta.setHorizontalSpacing(18)
        meta.setVerticalSpacing(6)
        runtime_str = f'Python {platform.python_version()} · PySide6'
        for key, value in (
            ('Created by', 'Rahmat Rezaei'),
            ('License', 'MIT License (Free & Open Source)'),
            ('Engine', 'Parallel HTTP/1.1 keep-alive segments (zero-copy staging), FTP & parallel HLS'),
            ('Integration', 'Chrome & Firefox bridge (:8769) · Auto clipboard detection'),
            ('Runtime', runtime_str),
        ):
            val_lbl = _label(value, 'downloadMeta', wrap=True)
            meta.addRow(_label(key, 'sectionHeading'), val_lbl)
        body.addLayout(meta)

        self.copy_status = _label('', 'chronoOk')
        self.copy_status.hide()
        body.addWidget(self.copy_status)

        actions = QHBoxLayout()
        copy_btn = QPushButton('Copy version info')
        copy_btn.setAutoDefault(False)

        def copy_info():
            QApplication.clipboard().setText(
                f'VeloGet {version} (Windows x64)\nCreated by Rahmat Rezaei\nLicense: MIT\nRuntime: {runtime_str}'
            )
            self.copy_status.setText('Copied to clipboard.')
            self.copy_status.show()

        copy_btn.clicked.connect(copy_info)
        actions.addWidget(copy_btn)
        actions.addStretch(1)
        close_btn = QPushButton('Close')
        close_btn.setObjectName('primary')
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        actions.addWidget(close_btn)
        body.addLayout(actions)
