"""VeloGet — an original open-source Windows desktop download manager."""

import argparse
from datetime import datetime
import logging
import ntpath
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

from PySide6.QtCore import QDateTime, QEvent, QItemSelectionModel, QMimeData, QRect, QSize, Qt, QTime, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QDrag, QGuiApplication, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox,
    QFileDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QStackedWidget,
    QSystemTrayIcon, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from activity import line_icon
from bridge import BrowserBridge, verify_direct_download
from chronograph import ChronographDial, DialActionLayout, ElidedLabel, ThrottleBank
from completion import CompletionPrompt
from dialogs import (
    AboutDialog, AddDialog, BatchDialog, BrowserDownloadDialog, CategoryRulesDialog, JobPropertiesDialog,
    PageDialog, RefreshLinkDialog, SettingsDialog, ShutdownCountdownDialog, SpeedLimitDialog,
)
from download_window import DownloadWindow
from file_icons import FileIconWidget, file_qicon
from grabber_schedule import GrabberScheduler
from instance import LaunchServer, forward_launch
from manager import (
    AWAITING_BROWSER,
    ACTIVE, ARCHIVES, DOCUMENTS, IMAGES, MEDIA, PROGRAMS, RESUMABLE, SUBTITLES,
    DuplicateDownload, Manager, QueueInUse, data_directory,
    due_label, format_bytes, is_expired_link_error, is_hls, validate_url,
)
from orbit import duration
from onboarding import OnboardingDialog
from proxy_routing import default_ssl_context
from queue_actions import drained_queues, run_completion_action
from queue_io import export_ef2, export_txt, export_wlq, import_queue_file
from sources import DEFAULT_EXTENSIONS
from theme import GlassBackground, GlassPanel, ProgressDelegate, SPACE, colors, styles, ui_font
from windows_files import reveal_in_explorer
from updates import UpdateController, launch_installer
from windows_glass import DialogMaterial, configure_system_glass, prepare_system_glass, transparency_enabled


TITLE = 'VeloGet'
VERSION = '3.0.0'
HERE = Path(__file__).resolve().parent
ICON = HERE / 'assets' / 'veloget.ico'
COLUMNS = ('File', 'Status', 'Progress', 'Speed', 'Size', 'Queue', 'Time left', 'Category', 'Date added')
FILTERS = {
    'All downloads': None,
    'In progress': ACTIVE,
    'Up next': {'Queued', 'Scheduled', 'Held'},
    'Completed': {'Completed'},
    'Attention': {'Paused', 'Failed', 'Cancelled'},
}
FILTER_SHORT = (
    ('All', 'All downloads'),
    ('Active', 'In progress'),
    ('Up next', 'Up next'),
    ('Done', 'Completed'),
    ('Attention', 'Attention'),
)


def label(text, name=None):
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    return widget


def button(text, handler, *, primary=False):
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(handler)
    if primary:
        widget.setObjectName('primary')
    return widget


def pane(kind='panel'):
    return GlassPanel(kind)


class DownloadTable(QTableWidget):
    def __init__(self, selected):
        super().__init__(0, len(COLUMNS))
        self.selected_jobs = selected
        self.setDragEnabled(True)
        self.setIconSize(QSize(28, 28))

    def startDrag(self, _supported_actions):
        urls = [QUrl.fromLocalFile(job.target) for job in self.selected_jobs()
                if job.status == 'Completed' and Path(job.target).is_file()]
        if not urls:
            return
        mime = QMimeData()
        mime.setUrls(urls)
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class MainWindow(QMainWindow):
    _bridge_wakeup = Signal()

    def __init__(self, manager, *, preview=False):
        super().__init__()
        self._glass_prepared = prepare_system_glass(self)
        self._native_transparency = self._glass_prepared and transparency_enabled()
        self.manager = manager
        self.torrents = None
        self.grabber_scheduler = GrabberScheduler(manager.directory)
        self.grabber_error = ''
        self.preview = preview
        self.filter = 'All downloads'
        self.sort_column = None
        self.sort_reverse = False
        self.row_ids = []
        self._row_signatures = []
        self._inspected_id = ''
        self._last_scope_sample = 0.0
        self._last_tray_tip = ''
        self._shutdown_prompt_open = False
        self.bridge = None
        self.bridge_queue = SimpleQueue()
        self.takeover_events = SimpleQueue()
        self.takeover_jobs = {}
        self.takeover_prompts = {}
        self._acked_prompts = set()
        self._browser_dialogs = set()
        self.quit_requested = False
        self._force_quit = False
        self._hidden_to_tray = False
        self._dismissed_clipboard_url = ''
        self.tray = None
        self.completion_prompt = None
        self.pending_completions = []
        self.download_windows = {}
        self.clipboard_url = None
        self._pending_refresh_job_id = ''
        self._active_refresh_dialog = None
        self.setWindowTitle(TITLE)
        self.setWindowIcon(QIcon(str(ICON)))
        self.setMinimumSize(940, 620)
        self.resize(1240, 710)
        self.setAcceptDrops(True)
        if not preview:
            self._restore_window_geometry()

        self.surface = GlassBackground()
        self.surface.system_glass = self._native_transparency
        self.setCentralWidget(self.surface)
        self.shell = QVBoxLayout(self.surface)
        self.shell.setContentsMargins(SPACE['lg'], SPACE['md'], SPACE['lg'], SPACE['md'])
        self.shell.setSpacing(SPACE['md'])
        self._build_header()
        self.updates = UpdateController(self, VERSION)
        self.shell.addWidget(self.updates.strip)
        self._build_clipboard_bar()
        self._build_workspace()
        self._build_shortcuts()
        self.dialog_material = DialogMaterial(self)
        QApplication.styleHints().colorSchemeChanged.connect(self._system_appearance_changed)
        self.apply_appearance()
        self.refresh()

        self._bridge_wakeup.connect(self._handle_bridge_wakeup, Qt.ConnectionType.QueuedConnection)
        self._banner_timer = QTimer(self)
        self._banner_timer.setSingleShot(True)
        self._banner_timer.setInterval(8500)
        self._banner_timer.timeout.connect(self.banner.hide)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.tick)
        if self._glass_prepared:
            self.glass_timer = QTimer(self)
            self.glass_timer.setInterval(1800)
            self.glass_timer.timeout.connect(self._refresh_glass_policy)
        if not preview:
            self._sync_timers()
            self.timer.start()
            QApplication.clipboard().dataChanged.connect(self.clipboard_changed)
            QTimer.singleShot(0, self.start_bridge)
            self.create_tray()
            QTimer.singleShot(250, self.clipboard_changed)
            threading.Thread(target=default_ssl_context, name='veloget-ssl-warmup', daemon=True).start()
            if manager.saved_error:
                self.notify(manager.saved_error)

    def _build_header(self):
        strip = pane('rail')
        header = QHBoxLayout(strip)
        header.setContentsMargins(SPACE['lg'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        header.setSpacing(SPACE['sm'])

        self.brand_icon = QLabel()
        self.brand_icon.setPixmap(QIcon(str(ICON)).pixmap(22, 22))
        self.brand_icon.setFixedSize(22, 22)
        header.addWidget(self.brand_icon)
        header.addWidget(label('VeloGet', 'brand'))
        header.addSpacing(8)

        self.manifest_button = button('Manifest', self.show_transfers)
        self.manifest_button.setCheckable(True)
        self.manifest_button.setChecked(True)
        self.manifest_button.setProperty('nav', True)
        header.addWidget(self.manifest_button)

        self.main_menu = QMenu(self)
        self._overflow_nav = []
        for title, handler in (
            ('Torrents', self.open_torrents),
            ('Scheduler', self.edit_schedules),
            ('Grabber', self.open_grabber),
            ('Rules', self.edit_category_rules),
            ('Settings', self.edit_settings),
        ):
            nav = button(title, handler)
            nav.setProperty('nav', True)
            header.addWidget(nav)
            if title != 'Settings':
                self._overflow_nav.append((nav, self._add_menu(self.main_menu, title, handler)))

        header.addStretch(1)

        self.live_speed_pill = label('0 B/s', 'liveSpeedPill')
        header.addWidget(self.live_speed_pill)

        self.speed_button = button('Speed limit', self.edit_speed_limits)
        self.speed_button.setObjectName('speedLimiter')
        header.addWidget(self.speed_button)

        self.speed_off_button = button('Turn off', self.turn_off_speed_limits)
        self.speed_off_button.setObjectName('speedOffPill')
        self.speed_off_button.setToolTip('Turn off all global and per-download speed limits (Unlimited)')
        self.speed_off_button.hide()
        header.addWidget(self.speed_off_button)

        self.appearance_button = button('Light mode', self.toggle_appearance)
        self.appearance_button.setObjectName('themeToggle')
        header.addWidget(self.appearance_button)

        self.add_button = button('+ Add URL', self.add_downloads, primary=True)
        header.addWidget(self.add_button)

        self._add_menu(self.main_menu, 'Find page links…', self.find_links)
        self._add_menu(self.main_menu, 'Find identical files…', self.find_copies)
        self._add_menu(self.main_menu, 'Add URL range (1–500)…', self.add_url_range)
        self._add_menu(self.main_menu, 'Appearance && Calibre editions…', lambda: self.edit_settings(appearance=True))
        self._add_menu(self.main_menu, 'Setup guide (Browser && Extension)…', lambda: self.show_onboarding(manual=True))
        self._add_menu(self.main_menu, 'Browser connection (:8769)…', self.browser_help)
        self.main_menu.addSeparator()
        self._add_menu(self.main_menu, 'Pause all downloads', self.pause_all_downloads)
        self._add_menu(self.main_menu, 'Resume all downloads', self.resume_all_downloads)
        self._add_menu(self.main_menu, 'Retry failed downloads', self.retry_failed_downloads)
        self._add_menu(self.main_menu, 'Clear completed from list', self.clear_completed_downloads)
        self.main_menu.addSeparator()
        self._add_menu(self.main_menu, 'Import queue (.wlq / .ef2 / .txt)…', self.import_urls)
        self._add_menu(self.main_menu, 'Export selected (.wlq / .ef2 / .txt)…', self.export_urls)
        self._add_menu(self.main_menu, 'Open downloads folder', self.open_folder)
        self.main_menu.addSeparator()
        self.tray_action = self._add_menu(self.main_menu, 'Continue in notification area', self.hide_to_tray)
        self.tray_action.setEnabled(False)
        self._add_menu(self.main_menu, 'Check for updates…', self.check_updates)
        self._add_menu(self.main_menu, 'About VeloGet…', self.show_about)
        self._add_menu(self.main_menu, 'Quit', self.quit)

        self.menu_button = QPushButton('Menu')
        self.menu_button.setMenu(self.main_menu)
        header.addWidget(self.menu_button)
        self.shell.addWidget(strip)
        self._header_strip = strip
        strip.installEventFilter(self)

        self.banner = label('', 'banner')
        self.banner.setWordWrap(True)
        self.banner.hide()
        self.shell.addWidget(self.banner)

    def _build_clipboard_bar(self):
        self.clip_panel = pane('well')
        row = QHBoxLayout(self.clip_panel)
        row.setContentsMargins(12, 6, 10, 6)
        row.setSpacing(10)
        self.clip_icon = FileIconWidget(lambda: self.surface.tones, size=26)
        row.addWidget(self.clip_icon)
        self.clip_label = label('', 'muted')
        row.addWidget(self.clip_label, 1)
        add_now = button('Add now', self._accept_clipboard_url, primary=True)
        dismiss = button('Dismiss', self._dismiss_clipboard_bar)
        row.addWidget(add_now)
        row.addWidget(dismiss)
        self.clip_panel.hide()
        self.shell.addWidget(self.clip_panel)

    def _dismiss_clipboard_bar(self):
        self._dismissed_clipboard_url = self.clipboard_url or ''
        self.clip_panel.hide()

    def _accept_clipboard_url(self):
        url = self.clipboard_url
        self._dismissed_clipboard_url = url or ''
        self.clip_panel.hide()
        if url:
            self.add_downloads(urls=[url])

    def _build_workspace(self):
        split = QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(12)

        # LEFT 42%: CHRONOGRAPH INSTRUMENT STAGE
        left_panel = pane('panel')
        left_panel.setMinimumWidth(340)
        left_panel.setMaximumWidth(450)
        stage_layout = QVBoxLayout(left_panel)
        stage_layout.setContentsMargins(0, 0, 0, 0)
        self.transfer_scroll = QScrollArea()
        self.transfer_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.transfer_scroll.setWidgetResizable(True)
        self.transfer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.transfer_scroll.setStyleSheet('QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }')
        stage = QWidget()
        self.transfer_scroll.setWidget(stage)
        stage_layout.addWidget(self.transfer_scroll)
        left = QVBoxLayout(stage)
        left.setContentsMargins(SPACE['lg'], SPACE['lg'], SPACE['lg'], SPACE['lg'])
        left.setSpacing(SPACE['md'])

        dial_head = QHBoxLayout()
        dial_head.addWidget(label('Transfer dial', 'chronoLabel'))
        dial_head.addStretch(1)
        left.addLayout(dial_head)

        self.dial = ChronographDial(lambda: self.surface.tones, compact=False)
        left.addWidget(self.dial, 0, Qt.AlignmentFlag.AlignHCenter)

        # Active Selection Telemetry Card
        self.sel_card = pane('well')
        sel_layout = QVBoxLayout(self.sel_card)
        sel_layout.setContentsMargins(SPACE['md'], SPACE['md'], SPACE['md'], SPACE['md'])
        sel_layout.setSpacing(SPACE['sm'])

        sel_top = QHBoxLayout()
        sel_top.setSpacing(SPACE['md'])
        self.sel_icon = FileIconWidget(lambda: self.surface.tones, size=38)
        sel_top.addWidget(self.sel_icon, 0, Qt.AlignmentFlag.AlignTop)
        sel_names = QVBoxLayout()
        sel_names.setSpacing(SPACE['xs'])
        self.sel_name = ElidedLabel('VeloGet Ready', 'orbitName', middle=True)
        self.sel_meta = ElidedLabel('Drop a link or press Ctrl+N to start', 'hint')
        sel_names.addWidget(self.sel_name)
        sel_names.addWidget(self.sel_meta)
        sel_top.addLayout(sel_names, 1)
        sel_layout.addLayout(sel_top)

        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(SPACE['sm'])
        self.m_recv = self._mini_metric(metrics_row, 'Transferred')
        self.m_total = self._mini_metric(metrics_row, 'Size')
        self.m_guard = self._mini_metric(metrics_row, 'Virus scan')
        sel_layout.addLayout(metrics_row)

        dial_actions = DialActionLayout()
        self.dial_primary = button('Start / Resume', self._dial_primary_action, primary=True)
        self.dial_folder = button('Folder', self._dial_open_folder)
        self.dial_props = button('Properties', self._dial_open_properties)
        self.dial_popout = button('Monitor', self._dial_popout_window)
        for btn in (self.dial_primary, self.dial_folder, self.dial_props, self.dial_popout):
            dial_actions.addWidget(btn)
        sel_layout.addLayout(dial_actions)

        self.refresh_banner = pane('activity')
        rb_lay = QHBoxLayout(self.refresh_banner)
        rb_lay.setContentsMargins(SPACE['md'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        rb_lay.setSpacing(SPACE['sm'])
        self.refresh_banner_label = label('Download link expired — renew to resume without losing progress.', 'hint')
        self.refresh_banner_label.setWordWrap(True)
        rb_lay.addWidget(self.refresh_banner_label, 1)
        self.refresh_banner_btn = button('Refresh link…', self.refresh_job_link, primary=True)
        rb_lay.addWidget(self.refresh_banner_btn)
        self.refresh_banner.hide()
        sel_layout.addWidget(self.refresh_banner)
        left.addWidget(self.sel_card)

        # 60s Live Oscilloscope + Mechanical Hardware Cap Bank
        throttle_card = pane('well')
        t_lay = QVBoxLayout(throttle_card)
        t_lay.setContentsMargins(0, 0, 0, 0)
        self.throttle = ThrottleBank(lambda: self.surface.tones)
        self.throttle.cap_changed.connect(self._set_quick_global_cap)
        self.throttle.hold_toggled.connect(self._set_global_hold)
        t_lay.addWidget(self.throttle)
        left.addWidget(throttle_card)
        left.addStretch(1)
        split.addWidget(left_panel, 4)

        # RIGHT 58%: PRECISION TRANSFER MANIFEST
        self.records = pane('panel')
        right = QVBoxLayout(self.records)
        right.setContentsMargins(SPACE['lg'], SPACE['lg'], SPACE['lg'], SPACE['md'])
        right.setSpacing(SPACE['md'])

        # Top Filter Chips + Search + Batch Tools
        top_controls = QHBoxLayout()
        top_controls.setSpacing(SPACE['sm'])
        self._filter_buttons: dict[str, QPushButton] = {}
        for short, full_name in FILTER_SHORT:
            chip = QPushButton(short)
            chip.setCheckable(True)
            chip.setProperty('filterChip', True)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setChecked(full_name == self.filter)
            chip.clicked.connect(lambda _c=False, name=full_name: self.set_filter(name))
            top_controls.addWidget(chip)
            self._filter_buttons[full_name] = chip
        top_controls.addStretch(1)

        self.search = QLineEdit()
        self.search.setObjectName('globalSearch')
        self.search.setAccessibleName('Search downloads')
        self.search.setPlaceholderText('Search files… (Ctrl+K)')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.refresh)
        self.search.setMaximumWidth(240)
        top_controls.addWidget(self.search)
        right.addLayout(top_controls)

        # Secondary Queue / Category / Columns strip
        sub_controls = QHBoxLayout()
        sub_controls.setSpacing(8)
        self.queues = QComboBox()
        self.queues.setAccessibleName('Filter by queue')
        self.queues.currentIndexChanged.connect(self.refresh)
        self.queues.setMinimumWidth(115)
        sub_controls.addWidget(self.queues)
        self.categories = QComboBox()
        self.categories.setAccessibleName('Filter by category')
        self.categories.currentIndexChanged.connect(self.refresh)
        self.categories.setMinimumWidth(120)
        sub_controls.addWidget(self.categories)
        sub_controls.addStretch(1)

        self.count_label = label('', 'hint')
        sub_controls.addWidget(self.count_label)

        batch_menu = QMenu(self)
        self._add_menu(batch_menu, 'Add URL range (1–500)…', self.add_url_range)
        self._add_menu(batch_menu, 'Find page links…', self.find_links)
        batch_menu.addSeparator()
        self._add_menu(batch_menu, 'Import queue (.wlq / .ef2 / .txt)…', self.import_urls)
        self._add_menu(batch_menu, 'Export selected…', self.export_urls)
        batch_btn = QPushButton('Batch')
        batch_btn.setMenu(batch_menu)
        sub_controls.addWidget(batch_btn)

        self.columns_menu = QMenu(self)
        self.columns_menu.aboutToShow.connect(self.fill_columns_menu)
        columns_button = QPushButton('Columns')
        columns_button.setMenu(self.columns_menu)
        sub_controls.addWidget(columns_button)
        right.addLayout(sub_controls)

        # Manifest Table with Color-Coded File Icons & 8-Bar Segment Equalizer
        self.pages = QStackedWidget()
        self.table = DownloadTable(self.selected)
        self.table.setAccessibleName('Download transfers')
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setItemDelegateForColumn(2, ProgressDelegate(lambda: self.surface.tones, self.table))
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.verticalScrollBar().valueChanged.connect(self._paint_viewport)
        self.table.viewport().installEventFilter(self)
        self.table.itemDoubleClicked.connect(lambda _item: self.open_selected())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.open_context_menu)

        header = self.table.horizontalHeader()
        header.setMinimumHeight(36)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self.sort_by)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, width in enumerate((98, 134, 92, 86, 82, 92, 94, 136), 1):
            header.resizeSection(i, width)
        header.setSectionsMovable(True)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(lambda pos: self.columns_menu.popup(header.mapToGlobal(pos)))
        self._col_save_timer = QTimer(self)
        self._col_save_timer.setSingleShot(True)
        self._col_save_timer.setInterval(400)
        self._col_save_timer.timeout.connect(self.save_columns)
        self.restore_columns()
        header.sectionMoved.connect(self.save_columns)
        header.sectionResized.connect(self._schedule_column_save)
        self.pages.addWidget(self.table)

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addStretch()
        self.empty_title = label('VeloGet queue is empty', 'heading')
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_note = label('Drop a link anywhere on this window or press Ctrl+N to pop open Add Download.', 'muted')
        self.empty_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_note)
        empty_cta = button('+ Add download', self.add_downloads, primary=True)
        empty_layout.addWidget(empty_cta, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch()
        self.pages.addWidget(empty)
        right.addWidget(self.pages, 1)

        # Action Bar
        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.pause_button = button('Pause', lambda: self.act(self.manager.pause))
        self.resume_button = button('Resume', lambda: self.act(self.manager.resume))
        self.open_button = button('Open', self.open_selected)
        self.details_button = button('Monitor', self.show_details)
        self.props_button = button('Properties', self.edit_properties)
        for widget in (self.pause_button, self.resume_button, self.open_button, self.details_button, self.props_button):
            actions.addWidget(widget)
        self.action_menu = QMenu(self)
        self.more_button = QPushButton('More')
        self.more_button.setMenu(self.action_menu)
        self.action_menu.aboutToShow.connect(self.fill_action_menu)
        actions.addWidget(self.more_button)
        actions.addStretch()
        self.hold_button = button('Hold queue', self.toggle_queue)
        actions.addWidget(self.hold_button)
        right.addLayout(actions)
        self._transfer_actions = actions
        self.records.installEventFilter(self)

        # 3-Cell Instrument Footer (Rolling Allowance · Scheduler · Protection & Browser)
        footer_row = QHBoxLayout()
        footer_row.setSpacing(SPACE['sm'])
        self.f_quota = self._footer_cell(footer_row, 'Data allowance')
        self.f_sched = self._footer_cell(footer_row, 'Scheduler')

        guard_card = pane('well')
        guard_lay = QVBoxLayout(guard_card)
        guard_lay.setContentsMargins(SPACE['md'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        guard_lay.setSpacing(SPACE['xs'])
        guard_lay.addWidget(label('Protection & browser', 'chronoLabel'))
        toggle_row = QHBoxLayout()
        toggle_row.setContentsMargins(0, 0, 0, 0)
        toggle_row.setSpacing(SPACE['sm'])
        self.defender_toggle = button('Virus scan: Off', self.toggle_defender)
        self.defender_toggle.setCheckable(True)
        self.defender_toggle.setProperty('guardSwitch', True)
        self.defender_toggle.setToolTip('Scan downloads with the configured antivirus before saving them')
        self.bridge_toggle = button('Bridge: Off', self.toggle_bridge)
        self.bridge_toggle.setCheckable(True)
        self.bridge_toggle.setProperty('guardSwitch', True)
        self.bridge_toggle.setToolTip('Toggle local browser extension bridge on 127.0.0.1:8769')
        toggle_row.addWidget(self.defender_toggle)
        toggle_row.addWidget(self.bridge_toggle)
        guard_lay.addLayout(toggle_row)
        footer_row.addWidget(guard_card, 1)

        right.addLayout(footer_row)

        split.addWidget(self.records, 6)
        self.shell.addLayout(split, 1)

    @staticmethod
    def _mini_metric(parent_layout, title):
        box = QVBoxLayout()
        box.setSpacing(SPACE['xs'])
        box.addWidget(ElidedLabel(title, 'chronoLabel'))
        val = ElidedLabel('—', 'chronoValue')
        box.addWidget(val)
        parent_layout.addLayout(box, 1)
        return val

    @staticmethod
    def _footer_cell(parent_layout, title):
        card = pane('well')
        lay = QVBoxLayout(card)
        lay.setContentsMargins(SPACE['md'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        lay.setSpacing(SPACE['xs'])
        lay.addWidget(label(title, 'chronoLabel'))
        val = label('—', 'chronoValue')
        val.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(val)
        parent_layout.addWidget(card, 1)
        return val

    def _set_quick_global_cap(self, kib: int):
        if kib == 0:
            self.turn_off_speed_limits()
            return
        self.manager.settings.global_limit_kib = kib
        self.manager.settings.queue_paused = False
        self.manager.apply_speed_limits()
        self.manager.changed()
        self.refresh()

    def turn_off_speed_limits(self):
        self.manager.settings.limit_kib = 0
        self.manager.settings.global_limit_kib = 0
        self.manager.settings.queue_paused = False
        for job in self.manager.jobs.values():
            if job.speed_limit_kib:
                job.speed_limit_kib = None
        self.manager.apply_speed_limits()
        self.manager.changed()
        self.refresh()
        self.notify('Speed limits turned off (Unlimited).')

    def toggle_defender(self):
        enabled = not self.manager.settings.scan_downloads
        self.manager.settings.scan_downloads = enabled
        self.manager.changed()
        self.refresh()
        self.notify('Antivirus scanning enabled.' if enabled else 'Antivirus scanning turned off.')

    def toggle_bridge(self):
        enabled = not self.manager.settings.bridge_enabled
        self.manager.settings.bridge_enabled = enabled
        self.start_bridge()
        if enabled and self.bridge is None:
            self.manager.settings.bridge_enabled = False
        self.manager.changed()
        self.refresh()
        if self.bridge:
            self.notify(f'Browser bridge listening on 127.0.0.1:{self.bridge.port}.')
        elif not enabled:
            self.notify('Browser bridge turned off.')

    def _set_global_hold(self, paused: bool):
        self.manager.settings.queue_paused = paused
        self.manager.changed()
        self.refresh()

    def _inspected_job(self):
        picks = self.selected()
        if picks:
            self._inspected_id = picks[0].id
            return picks[0]
        if self._inspected_id and self._inspected_id in self.manager.jobs:
            return self.manager.jobs[self._inspected_id]
        for job in self.manager.jobs.values():
            if job.status in ACTIVE:
                return job
        for job in self.manager.jobs.values():
            return job
        return None

    def _dial_primary_action(self):
        job = self._inspected_job()
        if job is None:
            self.add_downloads()
            return
        if job.status == 'Completed':
            if not Path(job.target).is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(job.target)):
                self.error('File could not be opened', job.target)
        elif job.status in ACTIVE or job.status == 'Queued':
            self.manager.pause([job])
            self.refresh()
        elif job.status == 'Failed' and is_expired_link_error(job.error):
            self.refresh_job_link(job)
        else:
            self.manager.resume([job])
            self.refresh()

    def _dial_open_folder(self):
        job = self._inspected_job()
        if job is not None:
            if not reveal_in_explorer(job.target):
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(job.target).parent)))
        else:
            self.open_folder()

    def _dial_open_properties(self):
        job = self._inspected_job()
        if job is not None:
            self.edit_properties(job=job)

    def _dial_popout_window(self):
        job = self._inspected_job()
        if job is not None:
            self.open_download_window(job)

    def _restore_window_geometry(self):
        geom = getattr(self.manager.settings, 'window_geometry', [])
        if not (isinstance(geom, list) and len(geom) == 5 and all(type(v) is int for v in geom)):
            return
        x, y, w, h, maximized = geom
        rect = QRect(x, y, max(940, w), max(620, h))
        screens = QGuiApplication.screens()
        if screens and any(screen.availableGeometry().intersects(rect.adjusted(24, 24, -24, -24)) for screen in screens):
            self.setGeometry(rect)
            if maximized:
                self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

    def _save_window_geometry(self):
        if self.preview:
            return
        maximized = int(self.isMaximized())
        rect = self.normalGeometry() if self.isMaximized() else self.geometry()
        if rect.width() >= 940 and rect.height() >= 620:
            self.manager.settings.window_geometry = [rect.x(), rect.y(), rect.width(), rect.height(), maximized]
            self.manager._dirty = True

    def _schedule_column_save(self, *_args):
        if not self.preview and hasattr(self, '_col_save_timer'):
            self._col_save_timer.start()

    def restore_columns(self):
        saved = self.manager.settings.transfer_columns
        valid = [name for name in saved if isinstance(name, str) and name in COLUMNS] if isinstance(saved, list) else []
        visible = list(dict.fromkeys(['File', *valid])) if 'File' in valid else list(COLUMNS[:6])
        header = self.table.horizontalHeader()
        for position, name in enumerate(visible):
            header.moveSection(header.visualIndex(COLUMNS.index(name)), position)
        saved_widths = getattr(self.manager.settings, 'transfer_column_widths', {})
        for index, name in enumerate(COLUMNS):
            self.table.setColumnHidden(index, name not in visible)
            if index > 0 and isinstance(saved_widths, dict) and isinstance(saved_widths.get(name), int):
                header.resizeSection(index, max(48, min(1200, saved_widths[name])))

    def save_columns(self, *_args):
        if self.quit_requested or not self.manager.directory.exists():
            return
        header = self.table.horizontalHeader()
        self.manager.settings.transfer_columns = [
            COLUMNS[index] for pos in range(len(COLUMNS))
            if not self.table.isColumnHidden(index := header.logicalIndex(pos))
        ]
        widths = dict(getattr(self.manager.settings, 'transfer_column_widths', {}))
        for index, name in enumerate(COLUMNS):
            if index > 0 and not self.table.isColumnHidden(index):
                widths[name] = max(48, min(1200, header.sectionSize(index)))
        self.manager.settings.transfer_column_widths = widths
        self.manager.changed()

    def fill_columns_menu(self):
        self.columns_menu.clear()
        for index, name in enumerate(COLUMNS):
            action = self.columns_menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(index))
            action.setEnabled(index != 0)
            action.toggled.connect(lambda visible, i=index: self.set_column_visible(i, visible))

    def set_column_visible(self, index, visible):
        self.table.setColumnHidden(index, not visible)
        self.save_columns()

    def show_transfers(self):
        self.manifest_button.setChecked(True)

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _build_shortcuts(self):
        for key, handler in [
            ('Ctrl+N', self.add_downloads),
            ('Ctrl+T', self.open_torrents),
            ('Ctrl+K', self.focus_search),
            ('Ctrl+F', self.focus_search),
            ('Ctrl+,', self.edit_settings),
            ('Ctrl+Shift+V', self.paste_downloads),
            ('Ctrl+Shift+P', self.pause_all_downloads),
            ('Ctrl+Shift+R', self.resume_all_downloads),
        ]:
            action = QAction(self)
            action.setShortcut(QKeySequence(key))
            action.triggered.connect(handler)
            self.addAction(action)
        for key, handler in [
            ('Delete', self._table_delete_shortcut),
            ('Space', self._table_space_shortcut),
            ('Return', self.open_selected),
            ('Enter', self.open_selected),
        ]:
            act = QAction(self.table)
            act.setShortcut(QKeySequence(key))
            act.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            act.triggered.connect(handler)
            self.table.addAction(act)
        esc = QAction(self.search)
        esc.setShortcut(QKeySequence('Escape'))
        esc.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        esc.triggered.connect(self.search.clear)
        self.search.addAction(esc)

    def _table_delete_shortcut(self):
        picks = self.selected()
        if picks and all(job.status not in ACTIVE for job in picks):
            self.remove_selected()

    def _table_space_shortcut(self):
        picks = self.selected()
        if not picks:
            return
        if any(job.status in ACTIVE | {'Queued', 'Held', 'Scheduled'} for job in picks):
            self.act(self.manager.pause, picks)
        else:
            self.act(self.manager.resume, picks)

    def pause_all_downloads(self):
        count = self.manager.pause_all()
        self.refresh()
        self.notify(f'Paused {count} download' + ('' if count == 1 else 's') + '.' if count else 'No active or queued downloads to pause.')

    def resume_all_downloads(self):
        count = self.manager.resume_all()
        self.refresh()
        self.notify(f'Resumed {count} download' + ('' if count == 1 else 's') + '.' if count else 'No paused or failed downloads to resume.')

    def retry_failed_downloads(self):
        count = self.manager.retry_failed()
        self.refresh()
        self.notify(f'Retrying {count} failed download' + ('' if count == 1 else 's') + '.' if count else 'No failed downloads to retry.')

    def clear_completed_downloads(self):
        count = self.manager.clear_completed()
        self.refresh()
        self.notify(f'Cleared {count} completed entr' + ('y.' if count == 1 else 'ies.') if count else 'No completed downloads to clear.')

    @staticmethod
    def _add_menu(menu, title, handler, enabled=True):
        action = menu.addAction(title)
        action.setEnabled(enabled)
        action.triggered.connect(handler)
        return action

    def fill_action_menu(self):
        self.action_menu.clear()
        if self.hold_button.isHidden():
            self._add_menu(self.action_menu, self.hold_button.text(), self.toggle_queue)
            self.action_menu.addSeparator()
        self.populate_job_menu(self.action_menu)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            if (event.type() == QEvent.Type.Resize and len(self.row_ids) > 400
                    and hasattr(self, 'table') and watched is self.table.viewport()):
                QTimer.singleShot(0, self._paint_viewport)
            if watched is getattr(self, '_header_strip', None):
                controls = [widget for widget, _ in self._overflow_nav]
                compact = self._needs_overflow(watched.layout(), watched.width(), controls)
                for widget, action in self._overflow_nav:
                    widget.setVisible(not compact)
                    action.setVisible(compact)
            elif watched is getattr(self, 'records', None) and hasattr(self, '_transfer_actions'):
                controls = (self.props_button, self.hold_button)
                margins = watched.layout().contentsMargins()
                available = watched.width() - margins.left() - margins.right()
                compact = self._needs_overflow(self._transfer_actions, available, controls)
                for widget in controls:
                    widget.setVisible(not compact)
        return super().eventFilter(watched, event)

    @staticmethod
    def _needs_overflow(layout, available, collapsible):
        margins = layout.contentsMargins()
        width = margins.left() + margins.right()
        count = 0
        for index in range(layout.count()):
            item = layout.itemAt(index)
            widget = item.widget()
            if widget is None:
                width += item.sizeHint().width()
            elif widget in collapsible or not widget.isHidden():
                width += widget.sizeHint().width()
                count += 1
        return width + layout.spacing() * max(0, count - 1) > available

    def open_context_menu(self, pos):
        if not self.selected():
            return
        menu = QMenu(self)
        self.populate_job_menu(menu)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def populate_job_menu(self, menu):
        picks = self.selected()
        self._add_menu(menu, 'Properties && SHA-256…', self.edit_properties, len(picks) == 1)
        self._add_menu(menu, 'Download health…', self.download_health, len(picks) == 1)
        self._add_menu(menu, 'Open live monitor window', self.show_details, len(picks) == 1)
        self._add_menu(menu, 'Open download location', self.open_selection_folder, bool(picks))
        self._add_menu(menu, 'Copy download URLs', self.copy_urls, bool(picks))
        self._add_menu(menu, 'Export selected (.wlq / .ef2 / .txt)…', self.export_urls, bool(picks))
        menu.addSeparator()
        self._add_menu(menu, 'Move to queue', self.move_queue, bool(picks))
        prioritize = any(job.status in {'Queued', 'Scheduled', 'Held'} for job in picks)
        self._add_menu(menu, 'Move earlier in queue', lambda: self.move_priority('up'), prioritize)
        self._add_menu(menu, 'Move later in queue', lambda: self.move_priority('down'), prioritize)
        self._add_menu(menu, 'Change category', self.change_category, bool(picks))
        self._add_menu(menu, 'Schedule selected', self.schedule_selected,
                       any(job.status in RESUMABLE | {'Queued', 'Scheduled'} for job in picks))
        self._add_menu(menu, 'Update sign-in', self.update_credentials,
                       len(picks) == 1 and picks[0].status in RESUMABLE)
        self._add_menu(menu, 'Refresh download address…', lambda: self.refresh_job_link(),
                       len(picks) == 1 and picks[0].status in RESUMABLE)
        self._add_menu(menu, 'Change download address', self.change_address,
                       len(picks) == 1 and picks[0].status in RESUMABLE)
        menu.addSeparator()
        self._add_menu(menu, 'Cancel downloads', self.cancel_selected,
                       any(job.status not in {'Completed', 'Cancelled', 'Cancelling'} for job in picks))
        inactive = bool(picks) and all(job.status not in ACTIVE for job in picks)
        self._add_menu(menu, 'Remove from list', self.remove_selected, inactive)
        self._add_menu(menu, 'Delete file from disk…', self.delete_with_file_selected, inactive)

    def apply_appearance(self):
        settings = self.manager.settings
        self.surface.tones = colors(
            settings.appearance_mode,
            settings.glass_frost,
            getattr(settings, 'calibre_edition', 'ObsidianVermilion'),
        )
        if self.isVisible():
            self._configure_glass()
        sheet = styles(self.surface.tones, system_glass=self.surface.system_glass)
        self.setStyleSheet(sheet)
        icon_color = self.surface.tones['ink']
        target = 'Light' if self.surface.tones['dark'] else 'Dark'
        self.appearance_button.setText(target)
        self.appearance_button.setToolTip(f'Switch to {target.lower()} glass')
        self.appearance_button.setIcon(line_icon('sun' if self.surface.tones['dark'] else 'moon', icon_color))
        self.speed_button.setIcon(line_icon('speed', icon_color))
        self.menu_button.setIcon(line_icon('menu', icon_color))
        if getattr(self, 'search_icon', None):
            self.search.removeAction(self.search_icon)
        self.search_icon = self.search.addAction(line_icon('search', icon_color), QLineEdit.ActionPosition.LeadingPosition)
        self.surface.update()
        for window in list(self.download_windows.values()):
            window.sync_theme(self.surface.tones, sheet)
        for dialog in list(getattr(self, '_browser_dialogs', ())):
            dialog.setStyleSheet(sheet)
        if hasattr(self, 'dialog_material'):
            self.dialog_material.sync_visible()
        self.refresh()

    def _configure_glass(self):
        self.surface.system_glass = self._glass_prepared and configure_system_glass(
            self, dark=self.surface.tones['dark']
        )

    def _refresh_glass_policy(self):
        allowed = transparency_enabled()
        if self._native_transparency != allowed:
            self._native_transparency = allowed
            self.apply_appearance()

    def _sync_timers(self):
        active = bool(
            self.manager.busy
            or self.takeover_jobs
            or self.takeover_prompts
            or self.download_windows
            or (not self.manager.settings.queue_paused and any(
                j.status == 'Queued' and not self.manager.queue_held(j.queue)
                for j in self.manager.jobs.values()
            ))
        )
        target_ms = 250 if active else 1500
        if self.timer.interval() != target_ms:
            self.timer.setInterval(target_ms)
        if hasattr(self, 'glass_timer'):
            want_glass = self.isVisible() and not self.isMinimized() and not self._hidden_to_tray
            if want_glass and not self.glass_timer.isActive():
                self.glass_timer.start()
            elif not want_glass and self.glass_timer.isActive():
                self.glass_timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self._hidden_to_tray = False
        was_translucent = self.surface.system_glass
        self._configure_glass()
        if was_translucent != self.surface.system_glass:
            self.setStyleSheet(styles(self.surface.tones, system_glass=self.surface.system_glass))
        self.surface.update()
        self._sync_timers()
        self._show_pending_completions()

    def hideEvent(self, event):
        if hasattr(self, 'glass_timer'):
            self.glass_timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_timers()
            if not self.isMinimized():
                self.refresh()
            self._show_pending_completions()
        elif event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and not self.preview:
            self.clipboard_changed()
        elif event.type() == QEvent.Type.ThemeChange and hasattr(self, 'surface'):
            QTimer.singleShot(0, self.apply_appearance)

    def _system_appearance_changed(self, _scheme):
        if self.manager.settings.appearance_mode == 'system':
            self.apply_appearance()

    def toggle_appearance(self):
        self.manager.settings.appearance_mode = 'light' if self.surface.tones['dark'] else 'dark'
        self.manager.changed()
        self.apply_appearance()

    def notify(self, message):
        self.banner.setText(message)
        self.banner.show()
        self._banner_timer.start()

    def set_filter(self, name):
        self.filter = name
        for full_name, chip in self._filter_buttons.items():
            chip.setChecked(full_name == name)
        self.refresh()

    @staticmethod
    def reset_combo(combo, first, values):
        values = sorted(set(values), key=str.casefold)
        all_values = [first, *values]
        if [combo.itemText(i) for i in range(combo.count())] == all_values:
            return
        selected = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(first, '')
        for value in values:
            combo.addItem(value, value)
        combo.setCurrentIndex(max(0, combo.findData(selected)))
        combo.blockSignals(False)

    def _update_dial_stage(self):
        job = self._inspected_job()
        if job is None:
            self.dial.set_state(
                segments=[0] * 8, percent=None, status='READY',
                speed_text='DROP LINK', sub_text='CTRL+N TO ADD',
            )
            self.sel_icon.set_file('file')
            self.sel_name.setText('VeloGet Ready')
            self.sel_meta.setText('Drop a link or press Ctrl+N to start')
            self.m_recv.setText('—')
            self.m_total.setText('—')
            self.m_guard.setText('On' if self.manager.settings.scan_downloads else 'Off')
            self.dial_primary.setText('+ Add URL')
            self.refresh_banner.hide()
            for btn in (self.dial_props, self.dial_popout):
                btn.setEnabled(False)
            return

        rate = self.manager.speed(job)
        segs = self.manager.segments(job)
        pct = 100 if job.status == 'Completed' else (round(min(100, job.received / job.total * 100)) if job.total else 0)
        scanning = self.manager.scanning(job)
        eta = duration((job.total - job.received) / rate).removesuffix(' left') if rate and job.total and job.total > job.received else job.queue
        speed_txt = f'{format_bytes(rate)}/s' if rate else ('DONE' if job.status == 'Completed' else job.status.upper())

        self.dial.set_state(
            segments=segs,
            percent=pct,
            status='SCANNING' if scanning else job.status,
            speed_text=speed_txt,
            sub_text=f'{eta} · {job.queue}',
            active=job.status == 'Downloading',
            failed=job.status == 'Failed',
            completed=job.status == 'Completed',
        )
        self.sel_icon.set_file(job.name, job.url)
        if self.sel_name.text() != job.name:
            self.sel_name.setText(job.name)
        try:
            host = urlsplit(job.url).hostname or ''
        except ValueError:
            host = ''
        meta_txt = f'{host} · {job.queue} · {job.category}'
        if self.sel_meta.text() != meta_txt:
            self.sel_meta.setText(meta_txt)
        recv_txt, total_txt = format_bytes(job.received), format_bytes(job.total)
        if self.m_recv.text() != recv_txt:
            self.m_recv.setText(recv_txt)
        if self.m_total.text() != total_txt:
            self.m_total.setText(total_txt)
        guard = 'Scanning…' if scanning else 'On' if self.manager.settings.scan_downloads else 'Off'
        if self.m_guard.text() != guard:
            self.m_guard.setText(guard)
        expired = job.status in RESUMABLE and is_expired_link_error(job.error)
        if expired:
            partial_msg = (
                f'Expired link — renew URL to resume from {format_bytes(job.received)}.'
                if job.received > 0 else 'Download link expired — refresh URL to continue.'
            )
            self.refresh_banner_label.setText(partial_msg)
            self.refresh_banner.show()
        else:
            self.refresh_banner.hide()
        primary_txt = (
            'Pause' if job.status in ACTIVE
            else ('Open file' if job.status == 'Completed'
                  else ('Refresh link' if job.status == 'Failed' and expired else 'Resume'))
        )
        if self.dial_primary.text() != primary_txt:
            self.dial_primary.setText(primary_txt)
        for btn in (self.dial_props, self.dial_popout):
            btn.setEnabled(True)

    def refresh(self):
        picks = {job.id for job in self.selected()}
        jobs = list(self.manager.jobs.values())
        self.reset_combo(self.queues, 'All queues', self.queue_names())
        self.reset_combo(self.categories, 'All categories', (job.category for job in jobs))
        query = self.search.text().strip().casefold()
        allowed = FILTERS[self.filter]
        group, category = self.queues.currentData(), self.categories.currentData()
        visible = [job for job in jobs if (allowed is None or job.status in allowed)
                   and (not group or job.queue == group) and (not category or job.category == category)
                   and (not query or query in f'{job.name} {job.url} {job.status} {job.category} {job.queue}'.casefold())]
        keys = [lambda j: j.name.casefold(), lambda j: j.status,
                lambda j: j.received / max(1, j.total or 0), self.manager.speed,
                lambda j: j.total or 0, lambda j: j.queue.casefold(),
                lambda j: (j.total - j.received) / speed if j.total and (speed := self.manager.speed(j)) else float('inf'),
                lambda j: j.category.casefold(), lambda j: j.created]
        if self.sort_column is not None:
            visible.sort(key=keys[self.sort_column], reverse=self.sort_reverse)
        ids = [job.id for job in visible]
        rebuild = self.row_ids != ids
        self.row_ids = ids
        vscroll = self.table.verticalScrollBar().value() if rebuild else 0
        self._collecting_rows = True
        self.table.blockSignals(True)
        if rebuild:
            if max(self.table.rowCount(), len(visible)) > 400:
                self.table.clearContents()
            self.table.setRowCount(len(visible))
            self.table.clearSelection()
            self._row_signatures = [None] * len(visible)

        live_segments = self.manager.segments_snapshot()
        if rebuild:
            self.table.verticalScrollBar().setValue(vscroll)
            if picks:
                for i, job_id in enumerate(ids):
                    if job_id in picks:
                        idx = self.table.model().index(i, 0)
                        self.table.selectionModel().select(idx, QItemSelectionModel.SelectionFlag.Select |
                                                            QItemSelectionModel.SelectionFlag.Rows)
        self._collecting_rows = False
        self._paint_viewport(live=live_segments)
        self.table.blockSignals(False)
        self._refresh_summary(jobs, visible, live_segments)

    def _paint_viewport(self, *_args, live=None):
        if not self.row_ids or getattr(self, '_collecting_rows', False):
            return
        dark = self.surface.tones['dark']
        live_segments = self.manager.segments_snapshot() if live is None else live
        first, last = 0, len(self.row_ids)
        if last > 400:
            # QTableWidget keeps all indexes selectable. Only materialize the
            # visible band plus overscan, even on a jump to the final record.
            first = max(0, self.table.rowAt(0) - 12)
            last = min(last, first + 30 + self.table.viewport().height() // 44)
        for i in range(first, last):
            job = self.manager.jobs.get(self.row_ids[i])
            if job is None:
                continue
            progress = 100 if job.status == 'Completed' else (min(100, job.received / job.total * 100) if job.total else None)
            rate = self.manager.speed(job)
            status = job.status
            display_status = ('Scanning' if self.manager.scanning(job) else
                              'Refreshing' if self.manager.refreshing(job) else status)
            segs = self.manager.segments(job, live_segments)
            tone = {'Completed': 'success', 'Failed': 'error', 'Paused': 'warning',
                    'Downloading': 'accent'}.get(status, 'ink')
            color_hex = self.surface.tones[tone]
            signature = (job.target, job.url, job.notes, job.category, job.queue, job.created,
                         job.due, job.received, job.total, rate, status, display_status, job.error,
                         job.sync_error, tuple(segs), dark, color_hex)
            if self._row_signatures[i] == signature:
                continue
            self._row_signatures[i] = signature
            eta = duration((job.total - job.received) / rate).removesuffix(' left') if rate and job.total and job.total > job.received else '—'
            values = (job.name, display_status, f'{progress:.0f}%' if progress is not None else '—',
                      f'{format_bytes(rate)}/s' if rate else '—', format_bytes(job.total), job.queue,
                      eta, job.category, due_label(job.created))
            for j, value in enumerate(values):
                item = self.table.item(i, j)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(i, j, item)
                if item.text() != value:
                    item.setText(value)
                if j == 0:
                    icon_key = (job.name, job.url, dark)
                    if item.data(Qt.ItemDataRole.UserRole + 3) != icon_key:
                        item.setIcon(file_qicon(job.name, job.url, dark=dark, size=28, show_badge=False))
                        item.setData(Qt.ItemDataRole.UserRole + 3, icon_key)
                    tip = f'{job.target}\n{job.notes}' if job.notes else job.target
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
                elif j == 2:
                    prog_key = (progress, tuple(segs), status)
                    if item.data(Qt.ItemDataRole.UserRole + 3) != prog_key:
                        item.setData(Qt.ItemDataRole.UserRole, progress)
                        item.setData(Qt.ItemDataRole.UserRole + 1, segs)
                        item.setData(Qt.ItemDataRole.UserRole + 2, status)
                        item.setData(Qt.ItemDataRole.UserRole + 3, prog_key)
                elif j == 1:
                    if item.data(Qt.ItemDataRole.UserRole + 3) != color_hex:
                        item.setForeground(QColor(color_hex))
                        item.setData(Qt.ItemDataRole.UserRole + 3, color_hex)
                    tip = (job.error or (f'Last refresh: {job.sync_error}' if job.sync_error else '')
                           or (due_label(job.due) if job.due else display_status))
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
    def _refresh_summary(self, jobs, visible, live_segments):
        group = self.queues.currentData()
        self.pages.setCurrentWidget(self.table if visible else self.pages.widget(1))
        self.empty_title.setText('No matching downloads' if jobs else 'VeloGet queue is empty')
        self.empty_note.setText('Try a different filter or search.' if jobs else 'Drop a link anywhere on this window or press Ctrl+N to pop open Add Download.')

        in_progress = sum(job.status in ACTIVE for job in jobs)
        waiting = sum(job.status in {'Queued', 'Scheduled', 'Held'} for job in jobs)
        done_count = sum(job.status == 'Completed' for job in jobs)
        attention_count = sum(job.status in {'Paused', 'Failed', 'Cancelled'} for job in jobs)
        total_speed = sum(self.manager.speed(job) for job in jobs if job.status in ACTIVE)

        self.live_speed_pill.setText(f'↓ {format_bytes(total_speed)}/s' if total_speed > 0 else f'{in_progress} active · {waiting} waiting')
        filter_counts = {
            'All downloads': len(jobs),
            'In progress': in_progress,
            'Up next': waiting,
            'Completed': done_count,
            'Attention': attention_count,
        }
        for full_name, chip in self._filter_buttons.items():
            chip.setToolTip(f'{full_name} ({filter_counts.get(full_name, 0)})')
        caps = self.manager.settings
        self.throttle.sync_state(caps.global_limit_kib, caps.queue_paused, caps.limit_kib)
        self._update_dial_stage()

        # Update 3-cell footer telemetry
        qsnap = self.manager.quota_snapshot()
        if qsnap['limit_bytes']:
            self.f_quota.setText(f"{format_bytes(qsnap['used_bytes'])} / {format_bytes(qsnap['limit_bytes'])}")
        else:
            self.f_quota.setText('Unlimited')

        scheds = caps.queue_schedules
        self.f_sched.setText(f'{len(scheds)} active window' + ('' if len(scheds) == 1 else 's') if scheds else 'Always open')

        self.defender_toggle.setChecked(caps.scan_downloads)
        self.defender_toggle.setText('Virus scan: On' if caps.scan_downloads else 'Virus scan: Off')
        self.bridge_toggle.setChecked(bool(self.bridge))
        self.bridge_toggle.setText(f'Bridge :{self.bridge.port}' if self.bridge else 'Bridge: Off')

        limited = bool(caps.limit_kib or caps.global_limit_kib or any(job.speed_limit_kib for job in jobs))
        self.speed_button.setText('Cap · On' if limited else 'Speed limit')
        self.speed_off_button.setVisible(limited)
        self.speed_button.setToolTip(
            f'Total {format_bytes(caps.global_limit_kib * 1024) + "/s" if caps.global_limit_kib else "unlimited"}'
            f' · Per download {format_bytes(caps.limit_kib * 1024) + "/s" if caps.limit_kib else "unlimited"}'
        )
        self._refresh_monitors(live_segments)
        self._refresh_tray(in_progress, waiting, total_speed)
        if not jobs:
            count_txt = '0 downloads'
        else:
            summary_bits = [f'{len(visible)} of {len(jobs)} downloads']
            if in_progress:
                summary_bits.append(f'{in_progress} active')
            if attention_count:
                summary_bits.append(f'{attention_count} attention')
            count_txt = ' · '.join(summary_bits)
        if self.count_label.text() != count_txt:
            self.count_label.setText(count_txt)
        paused = group in caps.held_queues if group else caps.queue_paused
        operation = 'Release' if paused else 'Hold'
        hold_txt = f'{operation} queue' if group else f'{operation} all queues'
        if self.hold_button.text() != hold_txt:
            self.hold_button.setText(hold_txt)
        self.selection_changed(_update_dial=False)

    def selected(self):
        if not hasattr(self, 'table'):
            return []
        return [self.manager.jobs[self.row_ids[i.row()]] for i in self.table.selectionModel().selectedRows()
                if i.row() < len(self.row_ids) and self.row_ids[i.row()] in self.manager.jobs]

    def selection_changed(self, *, _update_dial=True):
        selected = self.selected()
        self.pause_button.setEnabled(any(job.status in {'Downloading', 'Queued', 'Held', 'Scheduled'}
                                         or job.window_paused for job in selected))
        self.resume_button.setEnabled(any(job.status in RESUMABLE | {'Scheduled'} for job in selected))
        self.open_button.setEnabled(len(selected) == 1 and selected[0].status == 'Completed')
        self.details_button.setEnabled(len(selected) == 1)
        self.props_button.setEnabled(len(selected) == 1)
        self.more_button.setEnabled(bool(selected))
        if selected:
            self._inspected_id = selected[0].id
            if _update_dial:
                self._update_dial_stage()

    def sort_by(self, column):
        self.sort_reverse = not self.sort_reverse if self.sort_column == column else False
        self.sort_column = column
        header = self.table.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.setSortIndicator(column, Qt.SortOrder.DescendingOrder if self.sort_reverse else Qt.SortOrder.AscendingOrder)
        self.refresh()

    def _add_with_review(self, urls, **options):
        """Review repeats together, leaving the original files and jobs intact."""
        urls = list(urls)
        try:
            return self.manager.add(urls, **options)
        except DuplicateDownload as exc:
            matches = exc.duplicates
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle('Duplicate download — VeloGet')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText('This download already exists.' if len(urls) == 1 else
                    f'{len(matches)} of {len(urls)} links appear to be duplicates.')
        def description(match):
            reason = {'disk': 'File already exists', 'batch': 'Repeated link'}.get(
                match.reason, match.status or 'Already in the queue')
            return f'{reason} — {match.target}'
        details = [description(match) for match in matches]
        box.setInformativeText('\n'.join(details[:3]) + '\n\nExisting files will be kept.')
        if len(details) > 3:
            box.setDetailedText('\n'.join(details))
        skip = box.addButton('Skip' if len(urls) == 1 else 'Skip duplicates', QMessageBox.ButtonRole.AcceptRole)
        copy = box.addButton('Download another copy' if len(urls) == 1 else 'Include copies',
                             QMessageBox.ButtonRole.ActionRole)
        if len(urls) > 1:
            box.addButton(QMessageBox.StandardButton.Cancel)
        else:
            box.setEscapeButton(skip)
        box.setDefaultButton(skip)
        box.exec()
        if box.clickedButton() is copy:
            return self.manager.add(urls, allow_duplicates=True, **options)
        if box.clickedButton() is skip:
            repeated = {match.index for match in matches}
            remaining = [url for i, url in enumerate(urls) if i not in repeated]
            if remaining:
                return self.manager.add(remaining, **options)
        return []

    def open_torrents(self, _checked=False, *, source=''):
        if self.quit_requested:
            return
        from torrent_ui import TorrentCenter
        if self.torrents is None:
            self.torrents = TorrentCenter(self)
        self.torrents.show()
        self.torrents.raise_()
        self.torrents.activateWindow()
        if source:
            self.torrents.review(source)

    def add_downloads(self, _checked=False, *, urls=None):
        if urls is None and self.manager.settings.clipboard:
            clip = self._clipboard_candidate()
            if clip:
                urls = [clip]
        dialog = AddDialog(self.manager.settings, links=urls, parent=self)
        while dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                payload = dict(dialog.payload)
                if 'magnet' in payload:
                    self.open_torrents(source=payload['magnet'])
                    return
                links = payload.pop('urls')
                if payload.get('username') and dialog.remember_login.isChecked():
                    from site_logins import origin, save
                    site = origin(links[0])
                    save(site, payload['username'], payload['password'])
                    if site not in self.manager.settings.login_origins:
                        self.manager.settings.login_origins.append(site)
                        self.manager.changed()
                jobs = self._add_with_review(links, **payload)
                if not jobs:
                    return
                if payload.get('folder') and payload.get('category'):
                    self.manager.remember_category_folder(payload['category'], payload['folder'])
            except (OSError, ValueError) as exc:
                self.error('Could not add downloads', str(exc))
                continue
            self.notify(f'Added {len(jobs)} download' + ('' if len(jobs) == 1 else 's') + '.')
            self._start_and_present_jobs(jobs, open_monitor=not payload.get('hold') and not payload.get('due'))
            break

    def edit_properties(self, _checked=False, *, job=None):
        target = job or (self.selected()[0] if len(self.selected()) == 1 else None)
        if target is None:
            return
        dialog = JobPropertiesDialog(target, self.manager.settings, self.queue_names(), parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.manager.apply_speed_limits()
            self.manager.changed()
            self.refresh()

    def edit_settings(self, _checked=False, *, appearance=False):
        dialog = SettingsDialog(self.manager.settings, parent=self)
        if appearance:
            dialog.tabs.setCurrentWidget(dialog.appearance_tab)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            old = self.manager.settings
            if dialog.forgotten_origins:
                from site_logins import forget
                try:
                    for site in dialog.forgotten_origins:
                        forget(site)
                        if site in old.login_origins:
                            old.login_origins.remove(site)
                    self.manager.changed()
                except OSError as exc:
                    self.error('Could not remove a saved login', str(exc))
                    return
                dialog.settings.login_origins = list(old.login_origins)
            if old.start_at_signin != dialog.settings.start_at_signin:
                from desktop_tools import set_startup
                try:
                    set_startup(dialog.settings.start_at_signin)
                except OSError as exc:
                    self.error('Could not change Windows startup', str(exc))
                    return
            self.manager.settings = dialog.settings
            self.manager.apply_speed_limits()
            self.manager.changed()
            if old.update_mode != dialog.settings.update_mode:
                self.updates.mode_changed()
            self.apply_appearance()
            if old.clipboard != dialog.settings.clipboard:
                self.clipboard_changed()
            if (old.bridge_enabled, old.bridge_token) != (dialog.settings.bridge_enabled, dialog.settings.bridge_token):
                self.start_bridge()

    def edit_speed_limits(self, _checked=False, *, parent=None, job=None):
        settings = self.manager.settings
        dialog = SpeedLimitDialog(settings, parent or self, job=job)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if getattr(dialog, 'turned_off', False):
                self.turn_off_speed_limits()
                return
            if job is None:
                settings.limit_kib = dialog.limit_kib
                profile = getattr(dialog, 'profile', None)
                if profile and profile.currentData():
                    settings.concurrent, settings.connections = profile.currentData()
            elif job.id in self.manager.jobs:
                job.speed_limit_kib = None if dialog.inherit.isChecked() else dialog.limit_kib
            settings.global_limit_kib = dialog.global_limit_kib
            self.manager.apply_speed_limits()
            self.manager.changed()
            self.refresh()

    def find_copies(self):
        from file_review import CopiesDialog
        dialog = CopiesDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def download_health(self):
        picks = self.selected()
        if len(picks) != 1:
            return
        job, = picks
        settings = self.manager.settings
        cap = self.manager.effective_limit(job)
        rate = self.manager.speed(job)
        parts = [job.name, f'{job.status}  ·  {format_bytes(rate)}/s  ·  {format_bytes(job.received)} received']
        if job.error:
            parts.append(job.error)
        if job.drive_session:
            parts.append('This file uses a signed-in browser session. Keep the browser open until it finishes.')
        elif job.resumable is False:
            parts.append('This source did not offer resumable ranges. More connections may have no effect.')
        elif job.resumable is True:
            parts.append('The source reported support for resuming this transfer.')
        if settings.queue_paused or self.manager.queue_held(job.queue):
            parts.append('The queue is on hold. Release it to allow new transfers.')
        if job.due:
            parts.append(f'Scheduled for {due_label(job.due)}.')
        if cap or settings.global_limit_kib:
            if cap:
                parts.append(f'File limit  ·  {format_bytes(cap * 1024)}/s')
            if settings.global_limit_kib:
                parts.append(f'Shared direct download limit  ·  {format_bytes(settings.global_limit_kib * 1024)}/s')
            parts.append('Use Speed limit to adjust these caps.')
        else:
            parts.append('No file or shared speed cap. Server limits, network conditions and disk activity can still affect throughput.')
        box = QMessageBox(self)
        box.setWindowTitle('Download health')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText('\n\n'.join(parts))
        box.exec()

    def find_links(self):
        dialog = PageDialog(parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.links:
            self.add_downloads(urls=dialog.links)

    def edit_category_rules(self):
        dialog = CategoryRulesDialog(self.manager.settings.category_rules, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.manager.settings.category_rules = dialog.rules
            self.manager.changed()

    def open_grabber(self):
        from grabber_dialog import GrabberDialog

        GrabberDialog(self, folder=self.manager.settings.folder, project_directory=self.manager.directory,
                      queues=self.queue_names(), queue_files=self._queue_grabber_files).exec()

    def _queue_grabber_files(self, urls, folder, queue, hold):
        jobs = self._add_with_review(urls, folder=folder, queue=queue, hold=hold)
        if not jobs:
            return
        self.notify(f'Added {len(jobs)} site download' + ('' if len(jobs) == 1 else 's') + '.')
        self.refresh()

    def add_url_range(self):
        dialog = BatchDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.add_downloads(urls=dialog.links)

    def edit_schedules(self):
        from scheduler_dialog import SchedulerDialog

        dialog = SchedulerDialog(self.manager.settings, queues=self.queue_names(), parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.manager.settings.queue_schedules = dialog.schedules
            self.manager.changed()
            self.refresh()

    def queue_names(self):
        names = {'Main', *self.manager.settings.queue_schedules}
        names.update(job.queue for job in self.manager.jobs.values())
        return sorted(names, key=str.casefold)

    def error(self, title, message):
        QMessageBox.warning(self, title, message)

    def act(self, action, targets=None):
        chosen = self.selected() if targets is None else [
            self.manager.jobs[job.id] for job in targets if job.id in self.manager.jobs
        ]
        try:
            action(chosen)
        except OSError as exc:
            self.error('Could not update the queue', str(exc))
        self.refresh()

    def toggle_queue(self):
        self.manager.toggle_queue(self.queues.currentData() or '')
        self.refresh()

    def move_priority(self, direction):
        if self.manager.move_priority(self.selected(), direction):
            self.sort_column = None
            self.table.horizontalHeader().setSortIndicatorShown(False)
            self.refresh()

    def cancel_selected(self):
        picks = self.selected()
        if not picks:
            return
        if QMessageBox.question(self, 'Cancel selected downloads?', 'Cancel these downloads and discard their partial files?',
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.act(self.manager.cancel, picks)

    def remove_selected(self):
        picks = self.selected()
        if not picks:
            return
        if QMessageBox.question(self, 'Remove selected entries?', 'Remove these entries from the download list? Saved files on disk will be kept.',
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.act(self.manager.remove, picks)

    def delete_with_file_selected(self):
        picks = self.selected()
        if not picks:
            return
        msg = f'Permanently delete {len(picks)} download(s) from the list AND delete their downloaded file(s) from disk?'
        if QMessageBox.question(self, 'Delete files from disk?', msg,
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.act(self.manager.delete_with_file, picks)

    def move_queue(self):
        value, ok = QInputDialog.getItem(self, 'Move to queue', 'Queue name', self.queue_names(), 0, True)
        if ok and value.strip():
            for job in self.selected():
                job.queue = value.strip()
            self.manager.changed()
            self.refresh()

    def change_category(self):
        choices = sorted(set(job.category for job in self.manager.jobs.values()), key=str.casefold)
        value, ok = QInputDialog.getItem(self, 'Change category', 'Category', choices, 0, True)
        if ok and value.strip():
            for job in self.selected():
                job.category = value.strip()
            self.manager.changed()
            self.refresh()

    def schedule_selected(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Schedule downloads')
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('Start at this time while VeloGet is running.'))
        now = QDateTime.currentDateTime()
        next_minute = now.addSecs(60 - now.time().second())
        next_minute.setTime(QTime(next_minute.time().hour(), next_minute.time().minute()))
        when = QDateTimeEdit(next_minute.addSecs(240))
        when.setMinimumDateTime(next_minute)
        when.setCalendarPopup(True)
        when.setDisplayFormat('yyyy-MM-dd HH:mm')
        when.setAccessibleName('Scheduled start time')
        layout.addWidget(when)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Save).setObjectName('primary')
        box.accepted.connect(dialog.accept)
        box.rejected.connect(dialog.reject)
        layout.addWidget(box)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.manager.schedule(self.selected(), float(when.dateTime().toSecsSinceEpoch()))
            except (OSError, ValueError) as exc:
                self.error('Could not schedule downloads', str(exc))
            self.refresh()

    def change_address(self):
        selected = self.selected()
        if len(selected) != 1:
            return
        job = selected[0]
        address, ok = QInputDialog.getText(self, 'Change download address',
                                           'New URL for this file. A changed source starts from the beginning.', text=job.url)
        if ok:
            try:
                self.manager.change_address(job, address)
            except ValueError as exc:
                self.error('Could not change address', str(exc))
            self.refresh()

    def refresh_job_link(self, job=None, *, parent=None):
        target = job if job is not None else self._inspected_job()
        if target is None or target.id not in self.manager.jobs:
            return
        if target.status not in RESUMABLE or target.id in self.manager._workers:
            self.error('Pause download first', 'Pause the transfer before refreshing its download address.')
            return
        dialog = RefreshLinkDialog(target, parent or self, bridge_active=bool(self.bridge))
        self._pending_refresh_job_id = target.id
        self._active_refresh_dialog = dialog
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.new_url:
                try:
                    self.manager.refresh_address(target, dialog.new_url, auto_resume=dialog.auto_resume)
                    self.notify(
                        f'Renewed link and resumed {target.name}.'
                        if dialog.auto_resume else f'Updated download address for {target.name}.'
                    )
                except (OSError, ValueError) as exc:
                    self.error('Could not refresh address', str(exc))
                self.refresh()
        finally:
            self._pending_refresh_job_id = ''
            self._active_refresh_dialog = None

    def update_credentials(self):
        selected = self.selected()
        if len(selected) != 1:
            return
        username, ok = QInputDialog.getText(self, 'Update sign-in', 'Username for this session')
        if not ok:
            return
        password, ok = QInputDialog.getText(self, 'Update sign-in', 'Password for this session', QLineEdit.EchoMode.Password)
        if ok:
            self.manager.credentials(selected[0], username, password)
            self.notify('Sign-in updated. Start or resume the download to try it.')

    def show_details(self):
        picks = self.selected()
        if len(picks) == 1:
            self.open_download_window(picks[0])

    def open_download_window(self, job, *, automatic=False):
        window = self.download_windows.get(job.id)
        if window is None:
            window = DownloadWindow(job, self)
            self.download_windows[job.id] = window

            def finished(_result, job_id=job.id, monitor=window):
                if self.download_windows.get(job_id) is monitor:
                    self.download_windows.pop(job_id)
                self._restore_if_unreachable()

            window.finished.connect(finished)
            window.command.connect(self.control_download_window)
            window.limit_requested.connect(lambda: self.edit_speed_limits(parent=window, job=job))
        settings = self.manager.settings
        window.sync_theme(self.surface.tones, self.styleSheet())
        window.update_download(
            job, self.manager.speed(job),
            limited=bool(self.manager.effective_limit(job) or settings.global_limit_kib),
            scanning=self.manager.scanning(job),
            segments=self.manager.segments(job),
        )
        window.setWindowIcon(QIcon(str(ICON)))
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, automatic)
        window.showNormal()
        if not automatic:
            window.raise_()
            window.activateWindow()

    def control_download_window(self, operation, job_id):
        job = self.manager.jobs.get(job_id)
        if job is None:
            return
        if operation == 'refresh_link':
            self.refresh_job_link(job, parent=self.download_windows.get(job_id, self))
            return
        actions = {'pause': self.manager.pause, 'resume': self.manager.resume, 'cancel': self.manager.cancel}
        if operation == 'cancel':
            question = QMessageBox.question(
                self.download_windows.get(job_id, self), 'Cancel download?',
                'Cancel this download and discard its partial file?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if question != QMessageBox.StandardButton.Yes:
                return
        try:
            actions[operation]([job])
        except OSError as error:
            self.error('Could not update the download', str(error))
        self.refresh()

    def open_selected(self):
        selected = self.selected()
        if len(selected) != 1:
            return
        job = selected[0]
        if job.status != 'Completed':
            self.show_details()
        elif not Path(job.target).is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(job.target)):
            self.error('File could not be opened', job.target)

    def open_folder(self):
        folder = Path(self.manager.settings.folder)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.error('Could not open the folder', str(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def open_selection_folder(self):
        picks = self.selected()
        if picks:
            if not reveal_in_explorer(picks[0].target):
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(picks[0].target).parent)))

    def copy_urls(self):
        text = '\n'.join(job.url for job in self.selected())
        self._dismissed_clipboard_url = text
        QApplication.clipboard().setText(text)

    def import_urls(self):
        name, _ = QFileDialog.getOpenFileName(
            self, 'Import download queue', '',
            'VeloGet & IDM queues (*.wlq *.ef2 *.txt);;VeloGet Queue (*.wlq);;IDM Batch (*.ef2);;Text URLs (*.txt);;All files (*)',
        )
        if not name:
            return
        try:
            entries = import_queue_file(name)
        except (OSError, ValueError) as exc:
            self.error('Could not import queue', str(exc))
            return
        if Path(name).suffix.lower() == '.wlq':
            try:
                imported = self.manager.import_entries(entries)
            except (OSError, ValueError) as exc:
                self.error('Could not import queue', str(exc))
                return
            added = len(imported)
            skipped = len(entries) - added
            message = f'Imported {added} queue entr' + ('y.' if added == 1 else 'ies.')
            if skipped:
                message += f' Skipped {skipped} duplicate or unavailable entries.'
            self.notify(message)
            self.refresh()
        else:
            self.add_downloads(urls=[entry.url for entry in entries])

    def export_urls(self):
        picks = self.selected() or list(self.manager.jobs.values())
        if not picks:
            self.notify('Add downloads before exporting.')
            return
        name, selected_filter = QFileDialog.getSaveFileName(
            self, 'Export downloads', 'veloget-queue.wlq',
            'VeloGet Queue (*.wlq);;IDM Batch (*.ef2);;Text URLs (*.txt)',
        )
        if not name:
            return
        try:
            suffix = Path(name).suffix.lower()
            if suffix == '.ef2' or 'EF2' in selected_filter:
                export_ef2(picks, name)
            elif suffix == '.txt' or 'Text' in selected_filter:
                export_txt(picks, name)
            else:
                export_wlq(picks, name)
            self.notify(f'Exported {len(picks)} download(s) to {Path(name).name}.')
        except (OSError, ValueError) as exc:
            self.error('Could not export downloads', str(exc))

    def paste_downloads(self):
        text = QApplication.clipboard().text()
        self.add_downloads(urls=text.splitlines() if text else None)

    @staticmethod
    def _clipboard_filename(url: str) -> str:
        parsed = urlsplit(url)
        raw = parsed.path.rsplit('/', 1)[-1]
        name = unquote(raw).strip()
        if '.' in name and not name.startswith('.'):
            return ntpath.basename(name)
        query = parse_qs(parsed.query)
        for key in ('filename', 'file', 'name', 'download'):
            for val in query.get(key, ()):
                cand = ntpath.basename(unquote(val).strip())
                if '.' in cand and not cand.startswith('.'):
                    return cand
        for val in query.get('response-content-disposition', ()):
            match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', val, re.I)
            if match:
                cand = ntpath.basename(unquote(match[1]).strip())
                if '.' in cand and not cand.startswith('.'):
                    return cand
        return ntpath.basename(name) if name else url

    def _clipboard_candidate(self):
        try:
            url = validate_url(QApplication.clipboard().text())
        except ValueError:
            return ''
        if url == self._dismissed_clipboard_url:
            return ''
        if any(job.url == url and job.status != 'Cancelled' for job in self.manager.jobs.values()):
            return ''
        if getattr(self.manager.settings, 'clipboard_files_only', True) and not is_hls(url):
            fname = self._clipboard_filename(url)
            ext = Path(fname).suffix.lower()
            known = MEDIA | IMAGES | ARCHIVES | DOCUMENTS | PROGRAMS | SUBTITLES | set(DEFAULT_EXTENSIONS)
            rule_match = any(rule.matches(url, fname) for rule in self.manager.settings.category_rules)
            if ext not in known and not rule_match:
                return ''
        return url

    def clipboard_changed(self):
        url = self._clipboard_candidate() if self.manager.settings.clipboard else ''
        if not url:
            self.clipboard_url = None
            self.clip_panel.hide()
            return
        if url != self.clipboard_url or self.clip_panel.isHidden():
            self.clipboard_url = url
            fname = self._clipboard_filename(url)
            self.clip_icon.set_file(fname, url)
            self.clip_label.setText(f'Link detected on clipboard: {fname}')
            self.clip_panel.show()

    def dragEnterEvent(self, event):
        if self.dropped_urls(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        links = self.dropped_urls(event.mimeData())
        if links:
            event.acceptProposedAction()
            direct = []
            for link in links:
                if link.lower().startswith('magnet:') or os.path.isabs(link):
                    self.open_torrents(source=link)
                else:
                    direct.append(link)
            if direct:
                self.add_downloads(urls=direct)

    @staticmethod
    def dropped_urls(mime):
        candidates = [item.toLocalFile() if item.isLocalFile() else
                      item.toString(QUrl.ComponentFormattingOption.FullyEncoded) for item in mime.urls()]
        result = []
        for value in (candidates or mime.text().splitlines())[:200]:
            try:
                if value.lower().startswith('magnet:') or (os.path.isabs(value) and value.lower().endswith('.torrent')):
                    from torrent_links import validate_source
                    result.append(validate_source(value))
                else:
                    result.append(validate_url(value))
            except (OSError, ValueError):
                continue
        return result

    def start_bridge(self):
        self.stop_bridge()
        if self.manager.settings.bridge_enabled and not self.quit_requested:
            try:
                events = self.takeover_events
                urls = self.bridge_queue

                def on_url(url):
                    urls.put(url)
                    self._bridge_wakeup.emit()

                def on_takeover(receipt, url, filename, expected, confirm=False, exclusive=False,
                                *, referer='', user_agent='', cookies=''):
                    headers = {'referer': referer, 'user_agent': user_agent, 'cookies': cookies}
                    events.put((receipt, url, filename, expected, confirm, exclusive, headers))
                    self._bridge_wakeup.emit()

                def on_abandon(receipt):
                    events.put((receipt,))
                    self._bridge_wakeup.emit()

                def on_activate(receipt):
                    events.put((receipt, 'activate'))
                    self._bridge_wakeup.emit()

                def on_claimed_ack(receipt):
                    events.put((receipt, 'claimed_ack'))
                    self._bridge_wakeup.emit()

                def on_blocked():
                    events.put(('', 'blocked'))
                    self._bridge_wakeup.emit()

                def on_drive(url, name, stream):
                    events.put(('', 'drive', url, name, stream))
                    self._bridge_wakeup.emit()

                def verify_takeover(url, expected, *, referer='', user_agent='', cookies=''):
                    config = self.manager.settings
                    return verify_direct_download(
                        url, expected, config.proxy, config.proxy_bypass,
                        referer=referer, user_agent=user_agent, cookies=cookies,
                    )

                def on_url_context(url, page_url):
                    urls.put((url, page_url))
                    self._bridge_wakeup.emit()

                bridge = BrowserBridge(
                    self.manager.settings.bridge_token,
                    on_url,
                    on_takeover=on_takeover,
                    on_abandon=on_abandon,
                    on_url_context=on_url_context,
                    verify_takeover=verify_takeover,
                    on_activate=on_activate,
                    on_claimed_ack=on_claimed_ack,
                    on_blocked=on_blocked,
                    on_drive=on_drive,
                    on_magnet=on_url,
                    status_provider=self.manager.bridge_status_summary,
                )
                for job in self.manager.jobs.values():
                    if job.browser_handoff and job.status not in {'Completed', 'Cancelled'}:
                        bridge.restore_takeover(job.id, job.url, job.name, job.expected_bytes,
                                                activated=job.status != AWAITING_BROWSER)
                bridge.start()
                self.bridge = bridge
            except OSError as exc:
                self.notify(f'Browser connection is unavailable: {exc}')

    def stop_bridge(self):
        if self.bridge:
            self.bridge.close()
            self.bridge = None
        if self.takeover_jobs:
            self.manager.cancel(self.takeover_jobs.values())
            self.takeover_jobs.clear()
        self.takeover_events = SimpleQueue()
        self._acked_prompts.clear()
        for dialog in list(self.takeover_prompts.values()):
            dialog.reject()
        self.takeover_prompts.clear()
        for dialog in list(getattr(self, '_browser_dialogs', ())):
            dialog.reject()

    def _present_browser_dialog(self, dialog):
        sheet = styles(self.surface.tones, system_glass=False)
        dialog._orbit_owner = self
        dialog.setWindowIcon(QIcon(str(ICON)))
        dialog.setStyleSheet(sheet)
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._browser_dialogs.add(dialog)
        dialog.finished.connect(lambda _res, dlg=dialog: (
            self._browser_dialogs.discard(dlg),
            dlg.deleteLater(),
        ))
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()
        QApplication.alert(dialog, 0)

    def _start_and_present_jobs(self, jobs, *, open_monitor: bool = True):
        if not jobs:
            return
        self._inspected_id = jobs[0].id
        # A tiny file can finish on the first tick. Present the monitor while
        # the job is still queued, including browser jobs from older profiles.
        if open_monitor and len(jobs) == 1:
            live = self.manager.jobs.get(jobs[0].id)
            if (live is not None and live.status not in {'Completed', 'Cancelled'}
                    and (live.browser_source or self.manager.settings.show_transfer_window)):
                self.open_download_window(live, automatic=True)
        try:
            completed = self.manager.tick()
        except OSError as exc:
            self.notify(f'Could not update download data: {exc}')
            completed = []
        else:
            self.report_takeovers()
            self._report_downloads_completed(completed)
            self._run_queue_completions(completed)
        self.refresh()

    def _confirm_browser_file(self, receipt, url, filename, expected, *, exclusive=False,
                              request_headers=None):
        claimed = bool(self.bridge and self.bridge.claim_for_prompt(receipt))
        if self.bridge is None or not claimed:
            return
        prompt = BrowserDownloadDialog(
            self.manager.settings, url, filename=filename, expected_bytes=expected,
            queues=self.queue_names(), default_queue='Browser', is_takeover=True,
            duplicate_check=self.manager.check_duplicates,
            tones_fn=lambda: self.surface.tones, parent=None,
        )
        self.takeover_prompts[receipt] = prompt

        def chosen(result):
            current = self.takeover_prompts.pop(receipt, None)
            if current is None or self.bridge is None:
                self._acked_prompts.discard(receipt)
                return
            if result == QDialog.DialogCode.Accepted and prompt.action in ('start', 'later'):
                later = prompt.action == 'later'
                chosen_queue = (prompt.chosen_queue or 'Browser').strip() or 'Browser'
                chosen_name = prompt.chosen_name or filename
                browser_done = (
                    (not exclusive)
                    or (receipt in self._acked_prompts)
                    or self.bridge.consume_browser_cancelled(receipt)
                )
                self._acked_prompts.discard(receipt)
                if browser_done:
                    try:
                        job, = self.manager.add(
                            [url],
                            folder=prompt.chosen_folder,
                            name=chosen_name,
                            category=prompt.chosen_category,
                            queue=chosen_queue,
                            hold=(later and prompt.chosen_due is None),
                            due=(prompt.chosen_due if later else None),
                            expected_bytes=expected, browser_source=True,
                            allow_duplicates=prompt.allow_duplicates,
                            request_headers=request_headers,
                        )
                        if prompt.chosen_folder and prompt.chosen_category:
                            self.manager.remember_category_folder(prompt.chosen_category, prompt.chosen_folder)
                    except (OSError, ValueError) as exc:
                        self.notify(f'Download could not be added: {exc}')
                        return
                    if later:
                        self.refresh()
                    else:
                        self._start_and_present_jobs([job], open_monitor=True)
                else:
                    # Wait for browser cancellation ack before starting so both never download.
                    with self.bridge._takeover_lock:
                        still_tracked = receipt in self.bridge._takeovers
                    if not still_tracked:
                        self.notify('Download stayed in the browser.')
                        return
                    try:
                        self.manager.stage_browser_handoff(
                            receipt, url, later=later, folder=prompt.chosen_folder, name=chosen_name,
                            category=prompt.chosen_category, queue=chosen_queue,
                            due=(prompt.chosen_due if later else None),
                            expected_bytes=expected, allow_duplicates=prompt.allow_duplicates,
                            request_headers=request_headers,
                        )
                        if prompt.chosen_folder and prompt.chosen_category:
                            self.manager.remember_category_folder(prompt.chosen_category, prompt.chosen_folder)
                    except (OSError, ValueError) as exc:
                        self.notify(f'Download could not be staged: {exc}')
                        return
                    if self.bridge.is_browser_cancelled(receipt):
                        self.bridge.consume_browser_cancelled(receipt)
                        job = self.manager.activate_browser_handoff(receipt)
                        if job is not None:
                            self._start_and_present_jobs([job], open_monitor=not later)
                    else:
                        self.notify(f'Waiting for browser to release {chosen_name}…')
                        self.refresh()
            else:
                self._acked_prompts.discard(receipt)
                if self.bridge is not None:
                    self.bridge.cancel_takeover(receipt)

        prompt.finished.connect(chosen)
        self._present_browser_dialog(prompt)

    def _drive_prompt(self, url, name, stream):
        if stream.state != 'pending':
            return
        prompt = BrowserDownloadDialog(
            self.manager.settings, url, filename=name, expected_bytes=stream.size,
            queues=self.queue_names(), default_queue='Browser', is_takeover=True,
            duplicate_check=self.manager.check_duplicates, drive_session=True,
            tones_fn=lambda: self.surface.tones, parent=None)
        watcher = QTimer(prompt)
        watcher.setInterval(500)
        watcher.timeout.connect(lambda: prompt.reject() if stream.state == 'stopped' else None)
        watcher.start()

        def chosen(result):
            watcher.stop()
            if result != QDialog.DialogCode.Accepted or prompt.action != 'start' or stream.state != 'pending':
                stream.close()
                return
            try:
                jobs = self.manager.add(
                    [url], name=prompt.chosen_name, folder=prompt.chosen_folder,
                    category=prompt.chosen_category, queue=prompt.chosen_queue,
                    allow_duplicates=prompt.allow_duplicates, expected_bytes=stream.size or None,
                    browser_source=True, browser_stream=stream)
            except (OSError, ValueError) as exc:
                stream.close()
                self.error('Could not add Drive download', str(exc))
                return
            self._start_and_present_jobs(jobs)
        prompt.finished.connect(chosen)
        self._present_browser_dialog(prompt)

    def process_takeovers(self):
        if self.bridge is None:
            return
        for _ in range(100):
            try:
                receipt, *request = self.takeover_events.get_nowait()
            except Empty:
                break
            if request and request[0] == 'drive':
                self._drive_prompt(*request[1:])
                continue
            if request == ['blocked']:
                self.notify('VeloGet could not verify this file. Review the download in the VeloGet extension tab.')
                continue
            if not request:
                self._acked_prompts.discard(receipt)
                prompt = self.takeover_prompts.pop(receipt, None)
                if prompt is not None:
                    prompt.reject()
                    self.notify('Download stayed in the browser.')
                job = self.takeover_jobs.pop(receipt, None)
                if job is not None and job.id in self.manager.jobs:
                    self.manager.cancel([job])
                try:
                    self.manager.discard_browser_handoff(receipt)
                except OSError as exc:
                    self.notify(f'Could not clear the browser handoff: {exc}')
                else:
                    self.bridge.finish_discard(receipt)
                continue
            if request == ['claimed_ack']:
                if receipt in self.takeover_prompts:
                    self._acked_prompts.add(receipt)
                previous = self.manager.jobs.get(receipt)
                if previous is not None and previous.status == AWAITING_BROWSER:
                    self._acked_prompts.discard(receipt)
                    self.bridge.consume_browser_cancelled(receipt)
                    try:
                        job = self.manager.activate_browser_handoff(receipt)
                    except OSError as exc:
                        self.notify(f'Could not start the browser handoff: {exc}')
                    else:
                        if job is not None:
                            self._start_and_present_jobs([job], open_monitor=job.browser_handoff == 'start')
                continue
            if request == ['activate']:
                previous = self.manager.jobs.get(receipt)
                staged = previous is not None and previous.status == AWAITING_BROWSER
                try:
                    job = self.manager.activate_browser_handoff(receipt)
                except OSError as exc:
                    self.notify(f'Could not start the browser handoff: {exc}')
                else:
                    if job is not None:
                        self.bridge.mark_active(receipt)
                        if staged:
                            self._start_and_present_jobs([job], open_monitor=job.browser_handoff == 'start')
                continue
            url, filename, expected_bytes, *choice = request
            request_headers = None
            if choice and isinstance(choice[-1], dict):
                request_headers = choice.pop()
            exclusive = len(choice) > 1 and choice[1] is True
            # Never let an older extension or a migrated auto-start preference
            # bypass confirmation for a real browser download.
            self._confirm_browser_file(receipt, url, filename, expected_bytes, exclusive=exclusive,
                                       request_headers=request_headers)

    def _prompt_manual_browser_url(self, url: str, page_url: str = ''):
        prompt = BrowserDownloadDialog(
            self.manager.settings, url, page_url=page_url,
            queues=self.queue_names(), default_queue='Main', is_takeover=False,
            duplicate_check=self.manager.check_duplicates,
            tones_fn=lambda: self.surface.tones, parent=None,
        )

        def chosen(result):
            if prompt.disable_prompt and self.manager.settings.confirm_browser_downloads:
                self.manager.settings.confirm_browser_downloads = False
                self.manager.changed()
            if result != QDialog.DialogCode.Accepted or prompt.action not in ('start', 'later'):
                return
            later = prompt.action == 'later'
            try:
                jobs = self.manager.add(
                    [url],
                    folder=prompt.chosen_folder,
                    name=prompt.chosen_name,
                    category=prompt.chosen_category,
                    queue=prompt.chosen_queue,
                    hold=(later and prompt.chosen_due is None),
                    due=(prompt.chosen_due if later else None),
                    source_page=page_url,
                    allow_duplicates=prompt.allow_duplicates,
                )
                if prompt.chosen_folder and prompt.chosen_category:
                    self.manager.remember_category_folder(prompt.chosen_category, prompt.chosen_folder)
            except (OSError, ValueError) as exc:
                self.notify(f'Browser link could not be added: {exc}')
                return
            if later:
                self.notify(f'Saved {jobs[0].name} for later in {jobs[0].queue}.')
                self.refresh()
            else:
                self.notify(f'Started {jobs[0].name}.')
                self._start_and_present_jobs(jobs, open_monitor=True)

        prompt.finished.connect(chosen)
        self._present_browser_dialog(prompt)

    def _process_bridge_urls(self):
        if self.quit_requested:
            return False
        incoming = []
        while len(incoming) < 100:
            try:
                incoming.append(self.bridge_queue.get_nowait())
            except Empty:
                break
        if not incoming:
            return False
        for entry in incoming[:]:
            if isinstance(entry, str) and entry.lower().startswith('magnet:'):
                incoming.remove(entry)
                self.open_torrents(source=entry)
        if not incoming:
            return True
        pending_job = self.manager.jobs.get(self._pending_refresh_job_id) if self._pending_refresh_job_id else None
        if pending_job is not None and pending_job.status in RESUMABLE:
            first = incoming.pop(0)
            new_url, page_url = first if isinstance(first, tuple) else (first, '')
            try:
                self.manager.refresh_address(pending_job, new_url, source_page=page_url, auto_resume=True)
                dlg = self._active_refresh_dialog
                self._pending_refresh_job_id = ''
                self._active_refresh_dialog = None
                if dlg is not None:
                    dlg.reject()
                self.notify(f'Renewed link from browser and resumed {pending_job.name}.')
            except (OSError, ValueError) as exc:
                self.notify(f'Could not renew link from browser: {exc}')
        if not incoming:
            return False
        if len(incoming) == 1 and getattr(self.manager.settings, 'confirm_browser_downloads', True):
            item = incoming[0]
            url, page_url = item if isinstance(item, tuple) else (item, '')
            self._prompt_manual_browser_url(url, page_url)
            return True
        added_jobs, skipped = [], 0
        for item in incoming:
            url, page_url = item if isinstance(item, tuple) else (item, '')
            try:
                added_jobs.extend(self.manager.add([url], source_page=page_url))
            except DuplicateDownload:
                if len(incoming) == 1:
                    self._prompt_manual_browser_url(url, page_url)
                    return True
                skipped += 1
            except (OSError, ValueError) as exc:
                self.notify(f'Could not add browser link: {exc}')
        if skipped:
            self.notify(f'Added {len(added_jobs)} browser downloads. Skipped {skipped} duplicates.')
        elif added_jobs:
            self.notify(f'Browser sent {len(added_jobs)} download' + ('' if len(added_jobs) == 1 else 's') + '.')
        self._start_and_present_jobs(added_jobs, open_monitor=True)
        return True

    def _handle_bridge_wakeup(self):
        if self.quit_requested or self.preview:
            return
        self.process_takeovers()
        self._process_bridge_urls()

    def report_takeovers(self):
        if self.bridge is None:
            return
        for receipt, job in list(self.takeover_jobs.items()):
            if job.status == 'Completed':
                self.bridge.finish_takeover(receipt, job.received)
            elif job.status in {'Cancelled', 'Paused', 'Failed'} or job.id not in self.manager.jobs:
                self.bridge.finish_takeover(receipt, None)
            else:
                continue
            del self.takeover_jobs[receipt]

    def browser_help(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Chrome & Browser Connection')
        dialog.setMinimumWidth(520)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        layout.setSpacing(10)
        port = self.bridge.port if self.bridge else 8769
        state_text = (f'Bridge synced & listening at 127.0.0.1:{port}' if self.bridge and self.bridge.extension_paired
                      else (f'Bridge listening at 127.0.0.1:{port}' if self.bridge
                            else 'Browser bridge is currently off.'))
        status_lbl = label(state_text, 'heading')
        layout.addWidget(status_lbl)
        instructions = label(
            'Open the setup guide to allow one browser to pair for five minutes.\n'
            '1. Open chrome://extensions and turn ON Developer mode.\n'
            '2. Click Load unpacked and choose Browser Extensions\\Chromium.\n'
            '3. Open the extension while the guide is open, or copy the token below.'
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        token = QLineEdit(self.manager.settings.bridge_token)
        token.setReadOnly(True)
        token.setAccessibleName('Browser pairing token')
        token.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(token)
        row = QHBoxLayout()
        row.addWidget(button('Open setup guide…', lambda: (dialog.accept(), self.show_onboarding(manual=True))))
        row.addWidget(button('Open extension folder', lambda: self.open_extension('Chromium')))
        row.addWidget(button('Copy token', lambda: QApplication.clipboard().setText(token.text())))
        if not self.bridge:
            enable_btn = button('Enable bridge now', lambda: None)
            def turn_on_bridge():
                if not self.manager.settings.bridge_enabled:
                    self.toggle_bridge()
                if self.bridge:
                    status_lbl.setText(f'Bridge listening at 127.0.0.1:{self.bridge.port}')
                    enable_btn.setEnabled(False)
                    enable_btn.setText('Bridge enabled')
            enable_btn.clicked.connect(turn_on_bridge)
            row.addWidget(enable_btn)
        row.addStretch(1)
        row.addWidget(button('Done', dialog.accept, primary=True))
        layout.addLayout(row)
        dialog.exec()

    def show_onboarding(self, *, manual: bool = False):
        if not manual and self.manager.settings.onboarding_seen:
            return
        if not self.manager.settings.bridge_enabled:
            self.manager.settings.bridge_enabled = True
            self.manager.changed()
        if self.bridge is None:
            self.start_bridge()
        dlg = OnboardingDialog(
            lambda: self.surface.tones,
            ICON,
            is_synced_fn=lambda: bool(self.bridge and self.bridge.extension_paired),
            open_extension_fn=self.open_extension,
            token_provider=lambda: self.manager.settings.bridge_token,
            on_start_bridge_fn=lambda: self.start_bridge() if self.bridge is None else None,
            parent=self,
        )
        dlg.setStyleSheet(styles(self.surface.tones, system_glass=False))
        pairing_bridge = self.bridge
        if pairing_bridge:
            pairing_bridge.set_pairing_enabled(True)
        try:
            dlg.exec()
        finally:
            if pairing_bridge:
                pairing_bridge.set_pairing_enabled(False)
        if not self.manager.settings.onboarding_seen:
            self.manager.settings.onboarding_seen = True
            self.manager.changed()

    def open_extension(self, family: str = 'Chromium'):
        base = Path(sys.executable).parent / 'Browser Extensions' if getattr(sys, 'frozen', False) else HERE / 'browser-extension'
        sub = base / family
        target = sub if sub.is_dir() else base
        if not target.is_dir():
            self.notify('The extension folder was not found next to the program.')
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def create_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(QIcon(str(ICON)), self)
        self.tray.setToolTip(TITLE)
        menu = QMenu(self)
        menu.setObjectName('orbitTrayMenu')
        self._add_menu(menu, 'Add download…', self.add_downloads)
        self._add_menu(menu, 'Pause all', self.pause_all_downloads)
        self._add_menu(menu, 'Resume all', self.resume_all_downloads)
        self._add_menu(menu, 'Speed limit…', self.edit_speed_limits)
        self._add_menu(menu, 'Torrents…', self.open_torrents)
        self._add_menu(menu, 'Settings…', self.edit_settings)
        menu.addSeparator()
        self._add_menu(menu, 'Show VeloGet', self.show_from_tray)
        self._add_menu(menu, 'Check for updates…', self.check_updates)
        self._add_menu(menu, 'About VeloGet…', self.show_about)
        self._add_menu(menu, 'Quit', self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda why: self.show_from_tray()
                                    if why in (QSystemTrayIcon.ActivationReason.Trigger,
                                               QSystemTrayIcon.ActivationReason.DoubleClick) else None)
        self.tray.messageClicked.connect(self.show_from_tray)
        self.tray.show()
        self.tray_action.setEnabled(True)

    def check_updates(self):
        if not self.isVisible() or self.isMinimized():
            self.show_from_tray()
        self.updates.show_details(check=True)

    def show_about(self):
        AboutDialog(VERSION, ICON, self).exec()

    def hide_to_tray(self):
        if self.tray:
            self._hidden_to_tray = True
            self.tray.show()
            self.hide()
            self._sync_timers()

    def show_from_tray(self):
        self._hidden_to_tray = False
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.clipboard_changed()
        self.refresh()
        self._sync_timers()
        self._show_pending_completions()

    def _run_queue_completions(self, completed):
        if not completed or self.quit_requested:
            return
        actions = drained_queues(completed, self.manager.jobs.values(), self.manager.settings.queue_schedules)
        for queue_name, action, target_path in actions:
            try:
                if action == 'shutdown':
                    if self._shutdown_prompt_open:
                        continue
                    self._shutdown_prompt_open = True
                    try:
                        confirm = ShutdownCountdownDialog(queue_name, 30, self)
                        accepted = confirm.exec() == QDialog.DialogCode.Accepted
                    finally:
                        self._shutdown_prompt_open = False
                    if not accepted:
                        self.notify(f'Cancelled scheduled shutdown for queue "{queue_name}".')
                        continue
                run_completion_action(
                    action, target_path, queue_name=queue_name,
                    on_notify=self.notify,
                    on_exit=self.quit,
                )
            except (OSError, ValueError) as exc:
                self.notify(f'Queue "{queue_name}" completion action failed: {exc}')

    def _report_downloads_completed(self, jobs):
        if jobs and not self.quit_requested:
            for job in jobs:
                monitor = self.download_windows.get(job.id)
                if job.target.lower().endswith('.torrent') and Path(job.target).is_file():
                    QTimer.singleShot(0, lambda path=job.target: self.open_torrents(source=path))
                elif monitor is not None and monitor.auto_open_check.isChecked():
                    if Path(job.target).is_file():
                        QDesktopServices.openUrl(QUrl.fromLocalFile(job.target))
                if not self.manager.settings.show_completion and monitor is not None and monitor.auto_close_check.isChecked():
                    monitor.close()
        if jobs and self.manager.settings.completion_sound:
            from desktop_tools import play_finished
            try:
                play_finished(self.manager.settings.completion_sound)
            except (OSError, RuntimeError):
                self.notify('Could not play the configured completion sound.')
        if not jobs or not self.manager.settings.show_completion or self.quit_requested:
            return
        self.pending_completions.extend(jobs)
        self._show_pending_completions()

    def _show_pending_completions(self):
        if not getattr(self, 'pending_completions', None):
            return
        jobs, self.pending_completions = self.pending_completions, []
        if not self.manager.settings.show_completion or self.quit_requested:
            return
        prompt = self.completion_prompt
        existing = prompt is not None
        if existing:
            prompt.add_jobs(jobs)
        else:
            prompt = CompletionPrompt(self, jobs)
            self.completion_prompt = prompt
            prompt.setWindowIcon(self.windowIcon())
            prompt.setStyleSheet(styles(self.surface.tones, system_glass=False))
            prompt.finished.connect(lambda _result, dialog=prompt: self._completion_prompt_finished(dialog))
        background = not self.isActiveWindow() or not self.isVisible() or self.isMinimized()
        # Establish the replacement first so closing the last monitor cannot
        # restore the dashboard between the two independent windows.
        for job in jobs:
            monitor = self.download_windows.get(job.id)
            if monitor is not None:
                monitor.close()
        if existing:
            if not prompt.isActiveWindow():
                QApplication.alert(prompt, 0)
            return
        prompt.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, background)
        prompt.show()
        if background:
            QApplication.alert(prompt, 0)

    def _completion_prompt_finished(self, prompt):
        if self.completion_prompt is prompt:
            self.completion_prompt = None
        prompt.deleteLater()
        self._restore_if_unreachable()

    def _restore_if_unreachable(self):
        if (self._force_quit or self.quit_requested or self.isVisible() or self.tray is not None
                or self.download_windows or self.completion_prompt is not None
                or any(dialog.isVisible() for dialog in self._browser_dialogs)):
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _refresh_monitors(self, live_segments):
        for job_id, window in list(self.download_windows.items()):
            job = self.manager.jobs.get(job_id)
            if job is None:
                window.close()
            else:
                window.update_download(
                    job, self.manager.speed(job),
                    limited=bool(self.manager.effective_limit(job) or self.manager.settings.global_limit_kib),
                    scanning=self.manager.scanning(job),
                    segments=self.manager.segments(job, live_segments),
                )

    def _refresh_tray(self, in_progress, waiting, total_speed):
        if self.tray:
            tray_tip = f'{TITLE}\n{in_progress} active · {waiting} waiting · {format_bytes(total_speed)}/s'
            if tray_tip != self._last_tray_tip:
                self._last_tray_tip = tray_tip
                self.tray.setToolTip(tray_tip)

    def tick(self):
        if not self.quit_requested:
            self.process_takeovers()
            self._process_bridge_urls()
        try:
            completed = self.manager.tick()
        except OSError as exc:
            self.notify(f'Could not update download data: {exc}')
        else:
            self.report_takeovers()
            self._report_downloads_completed(completed)
            self._run_queue_completions(completed)
        self._report_scheduled_grabs()
        now = time.monotonic()
        if not self.preview and now - self._last_scope_sample >= 1.0:
            self._last_scope_sample = now
            total_speed = sum(self.manager.speed(job) for job in self.manager.jobs.values() if job.status in ACTIVE)
            if total_speed > 0 or any(self.throttle.graph.samples):
                self.throttle.push_speed(total_speed)
        if self.isVisible() and not self.isMinimized():
            self.refresh()
        else:
            if self.download_windows:
                self._refresh_monitors(self.manager.segments_snapshot())
            if self.tray:
                jobs = self.manager.jobs.values()
                self._refresh_tray(
                    sum(job.status in ACTIVE for job in jobs),
                    sum(job.status in {'Queued', 'Scheduled', 'Held'} for job in jobs),
                    sum(self.manager.speed(job) for job in jobs if job.status == 'Downloading'),
                )
        self._sync_timers()
        if self.quit_requested and not self.background_busy:
            self.close()

    def _report_scheduled_grabs(self):
        for run in self.grabber_scheduler.tick():
            if self.quit_requested or run.cancelled:
                continue
            message = (f'{run.project}: offline copy saved.' if run.result
                       else f'{run.project}: {run.error}')
            self.notify(message)
            if self.tray and (not self.isVisible() or self.isMinimized()):
                self.tray.showMessage('Offline site grabber', message, QSystemTrayIcon.MessageIcon.Information)
        error = self.grabber_scheduler.error
        if error != self.grabber_error:
            self.grabber_error = error
            if error and not self.quit_requested:
                self.notify(error)

    @property
    def background_busy(self):
        return self.manager.busy or self.grabber_scheduler.busy or bool(self.torrents and self.torrents.busy)

    def _close_torrents(self):
        if self.torrents:
            self.torrents.shutdown()
            self.torrents = None

    def quit(self):
        self._force_quit = True
        self.close()

    def closeEvent(self, event):
        if (not self._force_quit and not self.quit_requested and self.isVisible()
                and (self.download_windows or self.completion_prompt is not None)):
            event.ignore()
            if self.tray is not None:
                self.tray.show()
            self.hide()
            return
        if self.preview:
            self._close_torrents()
            self.updates.stop()
            if hasattr(self, 'dialog_material'):
                self.dialog_material.detach()
            event.accept()
            return
        if not self._force_quit and not self.quit_requested and self.manager.settings.close_to_tray and self.isVisible():
            if self.tray is None and QSystemTrayIcon.isSystemTrayAvailable():
                self.create_tray()
            if self.tray is not None:
                event.ignore()
                self.hide_to_tray()
                return
        if not self.quit_requested and self.background_busy:
            if not self._hidden_to_tray and QMessageBox.question(
                self, 'Pause and quit VeloGet?',
                'Transfers can resume later. An active site capture will be stopped.',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self._force_quit = False
                event.ignore()
                return
            self.quit_requested = True
            self._close_torrents()
            self.stop_bridge()
            self.manager.begin_close()
            self.grabber_scheduler.shutdown()
            self.notify('Saving progress and stopping background work…')
        if self.background_busy:
            event.ignore()
            return
        if hasattr(self, '_col_save_timer'):
            self._col_save_timer.stop()
        self._save_window_geometry()
        self._close_torrents()
        self.updates.stop()
        self.timer.stop()
        self.stop_bridge()
        for window in list(self.download_windows.values()):
            window.close()
        self.download_windows.clear()
        for dialog in list(getattr(self, '_browser_dialogs', ())):
            dialog.close()
        self._browser_dialogs.clear()
        if self.completion_prompt is not None:
            self.completion_prompt.close()
            self.completion_prompt = None
        if self.tray:
            self.tray.hide()
        if hasattr(self, 'dialog_material'):
            self.dialog_material.detach()
        self.manager.close()
        event.accept()
        app = QApplication.instance()
        if app is not None:
            QTimer.singleShot(0, app.quit)


def main():
    parser = argparse.ArgumentParser(prog=TITLE)
    parser.add_argument('--torrent', default='', metavar='FILE_OR_MAGNET', help='review a local torrent or magnet link')
    parser.add_argument('--add', action='append', default=[], metavar='URL', help='add a direct download URL')
    parser.add_argument('--folder', default='', metavar='PATH', help='destination for links added by --add')
    parser.add_argument('--queue', default='Main', metavar='NAME', help='queue for links added by --add')
    parser.add_argument('--later', action='store_true', help='hold links added by --add for later')
    parser.add_argument('--smoke-test', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--torrent-self-test', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--tray', action='store_true', help='start in the notification area')
    arguments = parser.parse_args()
    if arguments.torrent_self_test:
        import tempfile
        from tools.torrent_smoke import run_loopback_smoke
        run_loopback_smoke(tempfile.gettempdir())
        return 0
    if len(arguments.add) == 1 and arguments.add[0].lower().startswith('magnet:') and not arguments.torrent:
        arguments.torrent = arguments.add.pop()
    if arguments.torrent:
        from torrent_links import validate_source
        try:
            arguments.torrent = validate_source(arguments.torrent)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    application = QApplication(sys.argv[:1])
    application.setApplicationName(TITLE)
    application.setWindowIcon(QIcon(str(ICON)))
    application.setFont(ui_font(10))
    application.setStyle('Fusion')
    application.setQuitOnLastWindowClosed(False)
    try:
        directory = data_directory()
        directory.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=directory / 'wayline.log', level=logging.WARNING)
        manager = Manager(directory)
    except QueueInUse:
        if arguments.tray and not arguments.add and not arguments.torrent:
            return 0
        try:
            forward_launch(directory, arguments)
        except ValueError as exc:
            QMessageBox.warning(None, TITLE, str(exc))
            return 1
        return 0
    except (OSError, RuntimeError) as exc:
        QMessageBox.critical(None, 'VeloGet could not open', str(exc))
        return 1
    launch_jobs = []
    if arguments.add:
        try:
            launch_jobs = manager.add(arguments.add, folder=arguments.folder, queue=arguments.queue, hold=arguments.later)
        except (OSError, ValueError) as exc:
            manager.close()
            QMessageBox.warning(None, 'Could not add downloads', str(exc))
            return 1
    if os.name == 'nt' and not arguments.smoke_test and not os.environ.get('WAYLINE_DATA_DIR'):
        from desktop_tools import startup_registered
        try:
            manager.settings.start_at_signin = startup_registered()
        except OSError:
            logging.warning('Could not read the Windows sign-in setting.', exc_info=True)
    window = MainWindow(manager)
    if not arguments.smoke_test and not os.environ.get('WAYLINE_DATA_DIR') and getattr(sys, 'frozen', False):
        window.updates.start()
    def end_session(_mgr):
        window.updates.shutdown = True
        window._force_quit = True
    application.commitDataRequest.connect(end_session)
    window.launch_server = LaunchServer(window)
    if arguments.torrent:
        QTimer.singleShot(0, lambda: window.open_torrents(source=arguments.torrent))
    if arguments.add:
        window._start_and_present_jobs(launch_jobs, open_monitor=not arguments.later)
        if not window.tray and not window.download_windows and window.completion_prompt is None:
            window.show()
    elif not arguments.tray or not window.tray:
        window.show()
        if not arguments.torrent and not manager.settings.onboarding_seen and not arguments.smoke_test and not os.environ.get('WAYLINE_DATA_DIR'):
            QTimer.singleShot(180, window.show_onboarding)
    if arguments.smoke_test:
        if getattr(sys, 'frozen', False):
            import libtorrent
            if not libtorrent.version:
                raise RuntimeError('The packaged torrent engine did not load.')
        def close_when_idle():
            ready = not manager.settings.queue_paused and any(
                job.status == 'Queued' and not manager.queue_held(job.queue) for job in manager.jobs.values()
            )
            if window.background_busy or ready or not window.bridge_queue.empty() or not window.takeover_events.empty():
                QTimer.singleShot(350, close_when_idle)
            else:
                window.quit()

        QTimer.singleShot(600, close_when_idle)
    result = application.exec()
    # Release the queue and stop the bridge before Windows Installer touches the app.
    if window.updates.pending_install and not window.updates.shutdown:
        try:
            launch_installer(*window.updates.pending_install)
        except (OSError, ValueError, RuntimeError):
            QMessageBox.warning(None, 'Update could not start',
                                'VeloGet could not verify or open the installer. Reopen VeloGet and check for updates again.')
    return result


if __name__ == '__main__':
    sys.exit(main())
