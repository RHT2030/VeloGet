"""Desktop BitTorrent review, explicit peer consent and transfer controls."""
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDoubleSpinBox, QFileDialog,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
from manager import format_bytes
from orbit import duration
from torrent_engine import TorrentEngine
from torrent_links import validate_source

_ACTIVE = {'Checking', 'Metadata', 'Downloading', 'Seeding'}
_ROLE = Qt.ItemDataRole.UserRole


def _line(layout, *widgets):
    row = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            row.addStretch()
        else:
            row.addWidget(widget)
    layout.addLayout(row)


def _button(text, action):
    b = QPushButton(text)
    b.setAutoDefault(False)
    b.clicked.connect(action)
    return b


def _text(value=''):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _list(titles):
    tree = QTreeWidget()
    tree.setHeaderLabels(titles)
    tree.setRootIsDecorated(False)
    tree.setUniformRowHeights(True)
    tree.setStyleSheet('QTreeWidget::item { padding: 6px 4px; }'
                       'QTreeWidget::item:selected { background: #35445d; color: white; }')
    tree.setAlternatingRowColors(True)
    tree.header().setStretchLastSection(False)
    tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    for index in range(1, len(titles)):
        tree.setColumnWidth(index, 115)
    return tree


class TorrentCenter(QDialog):
    def __init__(self, parent, *, engine=None):
        super().__init__(parent)
        self.host = parent
        self.engine = engine or TorrentEngine(parent.manager.directory / 'torrents')
        self.setWindowTitle('Torrents — VeloGet')
        self.resize(955, 740)
        self._requests = []
        self._previous = {}
        self._selection = ''
        self._focus_id = ''
        self._file_key = None
        self._edited = False
        self._closed = False
        self._last_error = ''
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        heading = _text('Torrents')
        heading.setObjectName('dialogTitle')
        self.source = QLineEdit()
        self.source.setPlaceholderText('Paste a magnet link or choose a .torrent file')
        self.source.setAccessibleName('Magnet link or torrent file')
        self.source.returnPressed.connect(self.review_input)
        _line(layout, heading, self.source, _button('Browse…', self.browse), _button('Review', self.review_input))
        self.folder = QLineEdit(parent.manager.settings.folder)
        self.folder.setAccessibleName('Parent folder for new torrents')
        _line(layout, _text('Save new torrents in'), self.folder, _button('Choose folder…', self.choose_folder))
        layout.addWidget(_text('Review is offline. Fetching metadata or starting a download shares your IP with peers and trackers. '
                               'Peers can receive data while you download. Seeding after completion is off by default.'))
        self.jobs = _list(['Transfer', 'Status', 'Progress', 'Download', 'Upload', 'Peers / seeds'])
        self.jobs.setAccessibleName('BitTorrent transfers')
        self.jobs.setMinimumHeight(105)
        self.jobs.setColumnWidth(1, 154)
        self.jobs.currentItemChanged.connect(self.selection_changed)
        layout.addWidget(self.jobs, 4)
        self.meter = QProgressBar()
        self.meter.setRange(0, 1000)
        self.meter.setFixedHeight(15)
        self.meter.setTextVisible(False)
        self.meter.setAccessibleName('Selected download progress')
        layout.addWidget(self.meter)
        self.details = _text()
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.details)
        self.tabs = QTabWidget()
        file_tab = QWidget()
        files = QVBoxLayout(file_tab)
        self.files = _list(['Files to download', 'Size', 'Progress', 'Priority'])
        self.files.setAccessibleName('Check files to include')
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.itemChanged.connect(self.edit_priority)
        self.files.setMinimumHeight(80)
        files.addWidget(self.files)
        self.summary = _text()
        self.summary.setWordWrap(False)
        _line(files, _button('All', lambda: self.mark(4, True)), _button('None', lambda: self.mark(0, True)),
              _button('High priority', lambda: self.mark(7)), _button('Normal', lambda: self.mark(4)),
              None, self.summary)
        self.tabs.addTab(file_tab, 'Files')
        options = QWidget()
        settings = QVBoxLayout(options)
        self.dht = QCheckBox('DHT discovery')
        self.pex = QCheckBox('Peer exchange')
        self.sequential = QCheckBox('Sequential pieces')
        self.seed = QCheckBox('Seed after completion')
        self.ratio = QDoubleSpinBox()
        self.ratio.setRange(0, 1000)
        self.ratio.setSingleStep(0.25)
        self.ratio.setSpecialValueText('Unlimited')
        self.ratio.setAccessibleName('Stop seeding at upload ratio')
        self.seed.toggled.connect(self.ratio.setEnabled)
        self.down, self.up = QSpinBox(), QSpinBox()
        for box, name in ((self.down, 'Download'), (self.up, 'Upload')):
            box.setRange(0, 2097151)
            box.setSuffix(' KiB/s')
            box.setSpecialValueText('Unlimited')
            box.setAccessibleName(name + ' limit for this torrent')
        _line(settings, self.dht, self.pex, self.sequential, None)
        _line(settings, self.seed, _text('Stop at ratio'), self.ratio, None)
        _line(settings, _text('Download'), self.down, _text('Upload'), self.up, None)
        settings.addWidget(_text('DHT helps find peers for trackerless magnets. Private torrents restrict peer discovery. '
                                 'Limits apply only to this torrent. Press Apply or Start to use these settings.'))
        self.tabs.addTab(options, 'Network && seeding')
        self.trackers = _list(['Tracker host', 'Status', 'Failures'])
        self.tabs.addTab(self.trackers, 'Trackers')
        layout.addWidget(self.tabs, 5)
        self.note = _text('Choose a torrent above. Each transfer gets a separate folder.')
        layout.addWidget(self.note)
        self.start = _button('Start download', self.begin)
        self.start.setProperty('primary', True)
        self.pause = _button('Pause', lambda: self.submit(self.engine.pause, self._selection))
        self.check = _button('Recheck', lambda: self.submit(self.engine.recheck, self._selection))
        self.apply = _button('Apply', self.apply_options)
        self.remove = _button('Remove…', self.remove_job)
        self.reveal = _button('Open folder', self.show_folder)
        _line(layout, self.start, self.pause, self.apply, self.check, self.reveal, None, self.remove, _button('Close', self.hide))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(600)
        self.submit(self.engine.load)
        self.refresh()

    @property
    def busy(self):
        return bool(self._requests) or any(v in _ACTIVE for v in self._previous.values())

    def shutdown(self):
        self.timer.stop()
        self._closed = True
        self.hide()
        self.engine.close()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Choose a torrent', self.folder.text(), 'BitTorrent (*.torrent)')
        if path:
            self.source.setText(path)
            self.review_input()

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, 'Save new torrents in', self.folder.text())
        if folder:
            self.folder.setText(folder)

    def review(self, value):
        self.source.setText(value)
        self.review_input()

    def review_input(self):
        try:
            source = validate_source(self.source.text().strip())
            folder = self.folder.text().strip()
            if not Path(folder).is_absolute() or folder.startswith(('\\\\', '//')) or not Path(folder).is_dir():
                raise ValueError('Choose an existing local folder before adding a torrent.')
            add = self.engine.add_magnet if source.lower().startswith('magnet:') else self.engine.add_torrent
            self._focus_id = add(source, folder)
            self.source.clear()
            self.note.setText('Reading torrent information…')
            self.refresh()
        except (OSError, ValueError, RuntimeError) as exc:
            self.note.setText(str(exc))

    def submit(self, fn, *args, **kwargs):
        self._requests.append(fn(*args, **kwargs))
        self.timer.setInterval(300)

    def selected(self):
        return self.engine.snapshot(self._selection) if self._selection else None

    def selection_changed(self, current, _old):
        self._selection = current.data(0, _ROLE) if current else ''
        self._file_key = None
        self._edited = False
        job = self.selected()
        if job:
            config = job['config']
            for name in ('dht', 'pex', 'seed', 'sequential'):
                getattr(self, name).setChecked(config[name])
            self.ratio.setEnabled(config['seed'])
            self.ratio.setValue(config['ratio_limit'])
            self.down.setValue(config['download_limit'] // 1024)
            self.up.setValue(config['upload_limit'] // 1024)
        self._render(job)

    def config(self):
        return dict(sequential=self.sequential.isChecked(), dht=self.dht.isChecked(), pex=self.pex.isChecked(),
                    seed=self.seed.isChecked(), ratio_limit=self.ratio.value(),
                    download_limit=self.down.value() * 1024, upload_limit=self.up.value() * 1024)

    def priorities(self, job):
        result = [0] * len(job['files'])
        for i in range(self.files.topLevelItemCount()):
            item = self.files.topLevelItem(i)
            if item.checkState(0) == Qt.CheckState.Checked:
                result[item.data(0, _ROLE)] = item.data(3, _ROLE)
        if result and not any(result):
            raise ValueError('Select at least one file to download.')
        return result

    def begin(self):
        job = self.selected()
        if not job:
            return
        try:
            priorities = self.priorities(job)
            self.submit(self.engine.configure, job['id'], **self.config())
            if priorities:
                self.submit(self.engine.start, job['id'], priorities)
            else:
                self.submit(self.engine.fetch_metadata, job['id'])
            self.start.setEnabled(False)
        except ValueError as exc:
            self.note.setText(str(exc))

    def apply_options(self):
        job = self.selected()
        if not job:
            return
        try:
            priorities = self.priorities(job)
            self.submit(self.engine.configure, job['id'], **self.config())
            if self._edited and priorities:
                self.submit(self.engine.set_priorities, job['id'], priorities)
            self._edited = False
            self.note.setText('Torrent settings submitted. Changes apply to this transfer only.')
        except ValueError as exc:
            self.note.setText(str(exc))

    def remove_job(self):
        if self._selection and QMessageBox.question(
                self, 'Remove torrent?', 'Remove this transfer from VeloGet? All downloaded files will stay on disk.',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.submit(self.engine.remove, self._selection)

    def show_folder(self):
        job = self.selected()
        if job and job['save_path'] and Path(job['save_path']).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(job['save_path']))
        else:
            self.note.setText('The download folder is created when you start the transfer.')

    def mark(self, priority, all_files=False):
        self.files.blockSignals(True)
        items = (self.files.topLevelItem(i) for i in range(self.files.topLevelItemCount())) if all_files else self.files.selectedItems()
        for item in items:
            item.setCheckState(0, Qt.CheckState.Checked if priority else Qt.CheckState.Unchecked)
            if priority:
                item.setData(3, _ROLE, priority)
                item.setText(3, 'High' if priority > 4 else 'Normal')
        self.files.blockSignals(False)
        self.edit_priority()

    def edit_priority(self, *_):
        self._edited = True
        self.update_total()

    def update_total(self):
        total = count = 0
        for i in range(self.files.topLevelItemCount()):
            item = self.files.topLevelItem(i)
            if item.checkState(0) == Qt.CheckState.Checked:
                total += item.data(1, _ROLE)
                count += 1
        self.summary.setText(f'{count} selected  ·  {format_bytes(total)}')

    def refresh(self):
        if self._closed:
            return
        errors = []
        for future in list(self._requests):
            if future.done():
                self._requests.remove(future)
                if future.exception():
                    errors.append(str(future.exception()))
        rows = self.engine.snapshots(include_files=False)
        for job in rows:
            if job['status'] in {'Completed', 'Seeding'} and self._previous.get(job['id']) == 'Downloading':
                message = f"Torrent complete · {job['name']}"
                self.host.notify(message)
                if self.host.tray and not self.isVisible():
                    self.host.tray.showMessage('VeloGet', message)
        self._previous = {row['id']: row['status'] for row in rows}
        self.timer.setInterval(600 if self.isVisible() or self.busy else 4000)
        if not self.isVisible() and not self._focus_id:
            return
        self.jobs.blockSignals(True)
        current = self._focus_id or self._selection
        picked = None
        for i, job in enumerate(rows):
            item = self.jobs.topLevelItem(i)
            if item is None:
                item = QTreeWidgetItem(self.jobs)
            item.setData(0, _ROLE, job['id'])
            if job['id'] == current:
                picked = item
            for col, text in enumerate((job['name'], job['status'], f"{job['progress']:.1%}",
                                        f"{format_bytes(job['download_rate'])}/s", f"{format_bytes(job['upload_rate'])}/s",
                                        f"{job['peers']} / {job['seeds']}")):
                if item.text(col) != text:
                    item.setText(col, text)
        while self.jobs.topLevelItemCount() > len(rows):
            self.jobs.takeTopLevelItem(len(rows))
        picked = picked or self.jobs.topLevelItem(0)
        self.jobs.setCurrentItem(picked)
        self.jobs.blockSignals(False)
        if picked and self._focus_id == picked.data(0, _ROLE):
            self._focus_id = ''
        if (picked.data(0, _ROLE) if picked else '') != self._selection:
            self.selection_changed(picked, None)
        else:
            self._render(self.selected())
        if self.engine.error or errors:
            self.note.setText(self.engine.error or errors[0])

    def _render(self, job):
        status = job['status'] if job else ''
        ready = bool(job and job.get('infohash') and not job.get('duplicate_of'))
        has_files = bool(job and job['files'])
        self.start.setEnabled(ready and status not in _ACTIVE and not self._requests)
        self.start.setText('Fetch metadata' if job and not has_files else
                           'Resume' if status == 'Paused' else 'Start download')
        self.pause.setEnabled(status in _ACTIVE)
        self.apply.setEnabled(ready)
        self.check.setEnabled(ready and has_files and status not in _ACTIVE and job['approved'])
        self.remove.setEnabled(bool(job))
        self.reveal.setEnabled(bool(job and job['save_path']))
        self.meter.setValue(round(job['progress'] * 1000) if job else 0)
        if not job:
            self.files.clear()
            self.trackers.clear()
            self.details.setText('No transfers yet')
            self.update_total()
            return
        size = job['selected_size']
        speed = job['download_rate']
        eta = duration(size * (1 - job['progress']) / speed) if speed and job['progress'] < 1 else '—'
        self.details.setText(f"{format_bytes(size)} selected   ·   {job['pieces_done']} / {job['pieces_total']} pieces"
                             f"   ·   {format_bytes(job['uploaded'])} uploaded   ·   ETA {eta}")
        self.details.setToolTip(job['save_path'] or job['folder'])
        key = (job['id'], len(job['files']))
        new = key != self._file_key
        if new:
            self.files.clear()
            self._file_key = key
            self._edited = False
            self.tabs.setCurrentIndex(0 if has_files else 1)
        self.files.blockSignals(True)
        row = 0
        for f in job['files']:
            if f.get('pad'):
                continue
            if new:
                item = QTreeWidgetItem(self.files, [f['path'], format_bytes(f['size']), '',
                                                     'High' if f['priority'] > 4 else 'Normal'])
                item.setCheckState(0, Qt.CheckState.Checked if f['priority'] else Qt.CheckState.Unchecked)
                item.setData(0, _ROLE, f['index'])
                item.setData(1, _ROLE, f['size'])
                item.setData(3, _ROLE, f['priority'] or 4)
            else:
                item = self.files.topLevelItem(row)
            value = f"{f['progress']:.1%}"
            if item.text(2) != value:
                item.setText(2, value)
            row += 1
        self.files.blockSignals(False)
        if new:
            self.update_total()
        self.trackers.clear()
        for tracker in job['trackers']:
            try:
                host = urlsplit(tracker['url']).hostname or 'Unknown'
            except ValueError:
                host = 'Invalid host'
            QTreeWidgetItem(self.trackers, [host, 'Verified' if tracker['verified'] else 'Unverified', str(tracker['fails'])])
        state = (job['id'], status, job['error'], has_files, bool(job['peers']))
        if self._last_error != state:
            self._last_error = state
            text = job['error']
            if not text:
                if status == 'Metadata':
                    text = 'Finding peers for metadata only. If no tracker is available, try enabling DHT and press Apply.'
                elif not has_files:
                    text = 'Fetch metadata to see files before downloading. For a trackerless magnet, enable DHT first.'
                elif status == 'Downloading' and not job['peers']:
                    text = 'Waiting for peers. Check tracker status and discovery settings.'
                else:
                    text = job['save_path'] or job['folder']
            self.note.setText(text[:240])
